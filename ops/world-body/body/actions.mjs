// What the body can do in the world: look, walk, dig, collect, place, build and craft. An action gives [status, reason, data]
// (../README.md). The server decides what happened: a walk ends with a question that the server answers after all moves,
// a dig is `ok` only when the server sent air or a fluid for the cell after her last hit, and a place only when it sent
// the block for the cell and took one from her hand. A craft reads all slots from the server after each click.
//
// The way is a list of cells, but she is a box that is 0.6 wide and does not stop at once. So nothing that hurts or
// pushes her is in the 8 cells around a cell of the way: her box cannot reach farther. Each tick looks at the next place
// of the box too, because the server can move her or change a block.
import { setTimeout as sleep } from 'node:timers/promises'
import { SUBSTITUTES } from './substitutes.mjs'

const REACH = 4.5
const FAR = 32 // the longest walk, in blocks
const DROP = 3
const HALF = 0.3 // of the width of her box
const STEP = 0.6 // the height that she goes up with no jump
const NODES = 6000 // the path search stops after this many cells
const STEP_TICKS = 60
const CONFIRM_MS = 3000
const NEAR = 8 // `collect` takes the items that lie this near
const ITEMS = 16 // the most items that it goes to
const SLOW_MS = 1000 // more than the time of one cell of a way, also when she sneaks
const SPARE_MS = 12000 // the end of a walk, the pick-up and the answers of the server
const TICKS_MS = 100 // 2 ticks of the server: it sends the changes of her bag at the end of a tick
const PICKUP_MS = 2500 // an item that a player threw can be taken after 2 seconds
const NO_WAYS = 3 // the most cells beside one item that she looks for a way to
const OFFHAND = 45 // the slot of the other hand
const ITEM_DATA = 8 // where the data of a drop has the item
const TABLE = 'crafting_table'
const MOST = 64 // the most items that one craft is asked for
const CELLS = 16 // the most cells of one build
const END_MS = 3 * CONFIRM_MS + 1000 // of a craft: one click, and `tidy`
const VIEW = { side: 10, down: 4, up: 5, kinds: 40 }

const AIR = new Set(['air', 'cave_air', 'void_air'])
const WET = new Set(['water', 'lava', 'bubble_column', 'kelp', 'kelp_plant', 'seagrass', 'tall_seagrass'])
// Not near her. The last three can stand for a newer block that hurts or breaks.
const UNSAFE = new Set(['powder_snow', 'fire', 'soul_fire', 'cobweb', 'sweet_berry_bush', 'wither_rose', 'magma_block',
  'campfire', 'soul_campfire', 'cactus', 'nether_portal', 'end_portal', 'end_gateway', 'tripwire', 'big_dripleaf',
  'pointed_dripstone', 'frosted_ice', 'end_stone'])
const SLIDES = new Set(['ice', 'packed_ice', 'blue_ice', 'slime_block']) // she does not stop on these
const FALLS = /(^|_)(sand|gravel|concrete_powder|anvil|dragon_egg|scaffolding)$/
// Blocks that change more than their cell, or become a fluid: they drink water, move doors and pistons, melt, burn her.
const NOT_PLACED = new Set(['sponge', 'wet_sponge', 'redstone_block', 'ice', 'magma_block'])
const HANGS = { painting: 3, item_frame: 0.5, glow_item_frame: 0.5 } // around their place; a painting has up to 4 x 4 cells, and its place can be a corner
const AIMS = [[0.5, 0.5, 0.5], [0.5, 0.95, 0.5], [0.5, 0.05, 0.5], [0.05, 0.5, 0.5], [0.95, 0.5, 0.5], [0.5, 0.5, 0.05], [0.5, 0.5, 0.95]]
const SIDES = [[1, 0], [-1, 0], [0, 1], [0, -1]]
const AROUND = [[0, 1, 0], [0, -1, 0], ...SIDES.map(([dx, dz]) => [dx, 0, dz])]

const same = (a, b) => a.every((n, i) => n === b[i])
const point = p => [p.x, p.y, p.z]
const middle = ([x, , z]) => ({ x: x + 0.5, z: z + 0.5 })
const round = n => Math.round(n * 100) / 100
const far = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2])
const feet = bot => { const p = bot.entity.position; return [Math.floor(p.x), Math.floor(p.y + 0.2), Math.floor(p.z)] }
const near = (eye, cell) => far(eye, eye.map((n, i) => Math.min(Math.max(n, cell[i]), cell[i] + 1))) // to the cell
const full = block => !!block.shapes?.some(s => s.every((n, i) => n === (i < 3 ? 0 : 1))) // it fills its cell
const wet = block => WET.has(block.name) || !!block.isWaterlogged
const harms = block => !block || wet(block) || UNSAFE.has(block.name) // a cell that is not loaded can hide all of these
/** The columns of cells that her box covers. */
const columns = p => {
  const ends = n => [...new Set([Math.floor(n - HALF + 1e-6), Math.floor(n + HALF - 1e-6)])]
  return ends(p.x).flatMap(x => ends(p.z).map(z => [x, z]))
}
const speed = bot => Math.hypot(bot.entity.velocity.x, bot.entity.velocity.z)

/** Wait until `test` is true, `ms` at most. It throws when the signal ends the visit, so no action goes on after that. */
export async function until (test, ms, signal) {
  const end = performance.now() + ms
  while (true) {
    signal.throwIfAborted()
    if (test()) return true
    if (performance.now() >= end) return false
    await sleep(20, undefined, { signal })
  }
}

/** Wait for a promise of the library: true when it was kept, false when it was broken. It throws as `until` does. */
export async function settled (promise, signal) {
  let kept = null
  promise.then(() => { kept = true }, () => { kept = false })
  await until(() => kept !== null, Infinity, signal)
  return kept
}

/** The blocks as the server gave them, read one time for each cell. A cell that is not loaded is null. */
export class View {
  constructor (bot) { this.bot = bot; this.Vec3 = bot.entity.position.constructor; this.cells = new Map() }

  block (x, y, z) {
    const key = `${x},${y},${z}`
    if (!this.cells.has(key)) this.cells.set(key, this.bot.blockAt(new this.Vec3(x, y, z), false))
    return this.cells.get(key)
  }

  get eye () { const p = this.bot.entity.position; return [p.x, p.y + this.bot.entity.eyeHeight, p.z] }

  /** A straight line from her eyes to the cell touches no other block. */
  sees (cell, aims = AIMS) {
    const eye = this.eye.map((n, i) => n + (i + 1) * 1e-5) // a line through the edge of two blocks must meet one of them
    return aims.some(aim => {
      const to = cell.map((n, i) => n + aim[i]); const way = to.map((n, k) => n - eye[k])
      const cuts = [0, 1] // the parts of the line in each cell, as fractions of its length
      for (const k of [0, 1, 2]) {
        for (let n = Math.ceil(Math.min(eye[k], to[k])); n <= Math.max(eye[k], to[k]); n++) if (way[k]) cuts.push((n - eye[k]) / way[k])
      }
      cuts.sort((a, b) => a - b)
      for (let i = 1; i < cuts.length; i++) {
        if (cuts[i] - cuts[i - 1] < 1e-9) continue
        const at = eye.map((n, k) => Math.floor(n + way[k] * (cuts[i] + cuts[i - 1]) / 2))
        if (same(at, cell)) return true
        const block = this.block(...at)
        if (!block || block.shapes.some(s => {
          const ends = [0, 1, 2].map(k => [s[k], s[k + 3]].map(n => (at[k] + n - eye[k]) / way[k]).sort((a, b) => a - b))
          return Math.max(cuts[i - 1], ...ends.map(e => e[0])) <= Math.min(cuts[i], ...ends.map(e => e[1]))
        })) return false
      }
      return true
    })
  }

  /** A block beside it leaves a side free. This is fast, and most cells under the ground have no such side. */
  bare ([x, y, z]) {
    return AROUND.some(([dx, dy, dz]) => {
      const block = this.block(x + dx, y + dy, z + dz)
      return !!block && !full(block)
    })
  }

  open (x, y, z) {
    const block = this.block(x, y, z)
    return !harms(block) && !block.shapes.length
  }

  /** Nothing in this cell, or in the 8 around it, harms her. */
  safe (x, y, z) {
    for (let dx = -1; dx <= 1; dx++) for (let dz = -1; dz <= 1; dz++) if (harms(this.block(x + dx, y, z + dz))) return false
    return true
  }

  safeCell (x, y, z) { return [y - 1, y, y + 1, y + 2].every(level => this.safe(x, level, z)) }

  /** The height that her feet have in this cell, or null when she cannot stand there. */
  floor (x, y, z) {
    const height = block => { // of a block as wide as the cell
      if (harms(block) || SLIDES.has(block.name)) return 0
      return block.shapes.some(s => !s[0] && !s[2] && s[3] === 1 && s[5] === 1) ? Math.max(...block.shapes.map(s => s[4])) : 0
    }
    if (!this.open(x, y + 1, z)) return null
    if (!this.open(x, y, z)) { // a slab or a carpet in the cell
      const low = height(this.block(x, y, z))
      return low > 0 && low <= 0.5 && this.open(x, y + 2, z) ? y + low : null
    }
    const under = height(this.block(x, y - 1, z))
    return under > 0.8 && under <= 1 ? y - 1 + under : null
  }

  /** Her box at this place touches something that harms her. */
  touches (p) {
    return columns(p).some(([x, z]) => {
      for (let y = Math.floor(p.y - 0.1); y <= Math.floor(p.y + 1.79); y++) if (harms(this.block(x, y, z))) return true
      return false
    })
  }

  /** The highest block under her box at this place, as deep as she can fall. */
  ground (p) {
    let top = -Infinity
    for (const [x, z] of columns(p)) {
      for (let y = Math.floor(p.y + STEP); y >= Math.floor(p.y) - DROP - 1; y--) {
        for (const s of this.block(x, y, z)?.shapes ?? []) {
          const under = x + s[0] < p.x + HALF && x + s[3] > p.x - HALF && z + s[2] < p.z + HALF && z + s[5] > p.z - HALF
          if (under && y + s[4] <= p.y + STEP) top = Math.max(top, y + s[4])
        }
      }
    }
    return top
  }

  /** Beside this place, the ground is lower by more than a slab. */
  edge ({ cell: [x, , z], floor }) {
    return [-1, 0, 1].some(dx => [-1, 0, 1].some(dz => this.ground({ x: x + dx + 0.5, y: floor, z: z + dz + 0.5 }) < floor - STEP))
  }

  /** The cells that hold her box now, the nearest one first. */
  starts () {
    const p = this.bot.entity.position; const y = feet(this.bot)[1]
    if (this.touches(p)) return []
    const away = ([x, , z]) => Math.hypot(x + 0.5 - p.x, z + 0.5 - p.z)
    return columns(p).map(([x, z]) => [x, y, z]).filter(cell => Math.abs((this.floor(...cell) ?? Infinity) - p.y) < STEP).sort((a, b) => away(a) - away(b))
  }

  /** The cells of the shortest safe way, or null. It goes up 1 block at most, and down DROP. The first cell can be beside
   * something that harms her: then the way leads away from it. */
  way (from, to) {
    const start = { cell: from, floor: this.floor(...from) }
    const seen = new Set([from.join()]); const list = [start]
    for (let i = 0; i < list.length && i < NODES; i++) {
      const here = list[i]; const [x, y, z] = here.cell
      if (same(here.cell, to)) {
        const way = []
        for (let at = here; at; at = at.before) way.unshift(at)
        return way
      }
      for (const [dx, dz] of SIDES) {
        for (let dy = 1; dy >= -DROP; dy--) {
          const cell = [x + dx, y + dy, z + dz]
          if (seen.has(cell.join()) || far(cell, from) > FAR) continue
          const floor = this.floor(...cell)
          if (floor === null || floor - here.floor > 1.1 || here.floor - floor > DROP || !this.safeCell(...cell)) continue
          const clear = (x, y, z) => this.open(x, y, z) && this.safe(x, y, z)
          if (dy === 1 && !clear(x, y + 2, z)) continue
          let free = true
          for (let h = y + 1; h > cell[1] + 1; h--) free &&= clear(cell[0], h, cell[2])
          if (!free) continue
          seen.add(cell.join()); list.push({ cell, floor, before: here })
        }
      }
    }
    return null
  }
}

/** How many of each name. */
function counts (items) {
  const all = {}
  for (const { name, count } of items) all[name] = (all[name] ?? 0) + count
  return all
}

/** All that she has, also in the other hand: the server puts things there too. */
const carried = bot => counts([...bot.inventory.items(), bot.inventory.slots[OFFHAND]].filter(Boolean))

/** Her place and her state. Names of the game only: no text that a player or the server wrote. */
export function state (bot) {
  return {
    at: point(bot.entity.position).map(round), cell: feet(bot), health: round(bot.health), food: bot.food,
    time: bot.time.timeOfDay ?? null, hand: bot.heldItem?.name ?? null, bag: carried(bot)
  }
}

/** True when the server handled all that the body sent. A correction of her place comes before its answer. */
async function confirmed (bot, signal) {
  let answered = false
  const on = () => { answered = true }
  bot._client.once('statistics', on)
  try {
    bot._client.write('client_command', { actionId: 'request_stats' })
    return await until(() => answered, CONFIRM_MS, signal)
  } finally { bot._client.removeListener('statistics', on) }
}

/** True for a cell in the list `keep` of the config: a block there is a part of a building. */
const keeps = (bot, cell) => bot.kept.has(cell.join())

/** True for a cell in the part of the world that `look` reads. */
const inView = (bot, cell) => {
  const [dx, dy, dz] = cell.map((n, i) => n - feet(bot)[i])
  return Math.max(Math.abs(dx), Math.abs(dz)) <= VIEW.side && -dy <= VIEW.down && dy <= VIEW.up
}

function look (bot) {
  const view = new View(bot); const [x, y, z] = feet(bot); const cells = []; const kinds = new Map()
  const { side, down, up } = VIEW
  for (let i = -side; i <= side; i++) for (let j = -down; j <= up; j++) for (let k = -side; k <= side; k++) cells.push([x + i, y + j, z + k])
  const away = cell => far(view.eye, cell.map(n => n + 0.5))
  for (const at of cells.sort((a, b) => away(a) - away(b))) {
    const name = view.block(...at)?.name
    if (!name || AIR.has(name) || !view.bare(at) || !view.sees(at)) continue
    const had = kinds.get(name)
    // She cannot dig a block of a building, so another one of its kind takes its place. A table is for use where it stands.
    if (!had || (name !== TABLE && keeps(bot, had.at) && !keeps(bot, at))) { kinds.delete(name); kinds.set(name, { name, at, count: 1 + (had?.count ?? 0), sure: !SUBSTITUTES.has(name) }) } else had.count++
  }
  return ['ok', '', { ...state(bot), blocks: [...kinds.values()].slice(0, VIEW.kinds), more: Math.max(0, kinds.size - VIEW.kinds) }]
}

/** Go along the way. It gives the reason that stopped her, or ''. The library can run some ticks in one go, so the
 * look at her place is a part of each tick. */
async function follow (bot, way, begin, signal) {
  let i = -1; let end = null; let ticks = 0; let from; let to; let low; let rise
  const next = () => {
    const before = way[Math.max(0, i)]; const cell = way[++i]; ticks = 0
    if (!cell) { end = ''; return }
    const plan = new View(bot)
    if (plan.floor(...cell.cell) !== cell.floor || (i && !plan.safeCell(...cell.cell))) { end = 'way_changed'; return }
    from = i ? middle(before.cell) : begin; to = middle(cell.cell); low = Math.min(before.floor, cell.floor); rise = cell.floor - before.floor
    // `sneak` keeps her box on the block. On a way down it must not.
    bot.setControlState('sneak', Math.abs(rise) <= STEP && (plan.edge(before) || plan.edge(cell)))
  }
  const look = () => {
    const p = bot.entity.position; const v = bot.entity.velocity
    const line = [to.x - from.x, to.z - from.z]; const length = line[0] ** 2 + line[1] ** 2
    const part = length ? Math.min(1, Math.max(0, ((p.x - from.x) * line[0] + (p.z - from.z) * line[1]) / length)) : 1
    const aside = Math.hypot(from.x + part * line[0] - p.x, from.z + part * line[1] - p.z)
    // Where she stops when she lets go: one more step of the walk, then the slide.
    const view = new View(bot); const soon = { x: p.x + 4 * v.x, y: p.y, z: p.z + 4 * v.z }
    // Before she steps down, she looks at all that she falls through: DROP is 3, so `safeCell` covers it.
    const shut = rise < -STEP && bot.entity.onGround && !view.safeCell(...way[i].cell)
    if (aside > 0.7 || shut || view.touches(soon) || view.ground(soon) < low - STEP) end = 'way_changed'
    else if (Math.hypot(to.x - p.x, to.z - p.z) < 0.25 && bot.entity.onGround && Math.abs(p.y - way[i].floor) < 0.3) next()
    else if (++ticks > STEP_TICKS) end = 'blocked'
  }
  const tick = () => {
    if (end !== null || signal.aborted) return
    look()
    if (end !== null) { bot.clearControlStates(); bot.setControlState('sneak', true); return } // she still slides
    // In the air she slows down late, so she turns back before the middle.
    const p = bot.entity.position; const v = bot.entity.velocity; const ahead = bot.entity.onGround ? 0 : 4
    const dx = to.x - p.x - ahead * v.x; const dz = to.z - p.z - ahead * v.z
    bot.look(Math.atan2(-dx, -dz), 0, true)
    bot.setControlState('forward', Math.hypot(dx, dz) > 0.15)
    bot.setControlState('jump', rise > STEP && p.y < way[i].floor - 0.3)
  }
  next()
  bot.on('physicsTick', tick)
  try { await until(() => end !== null, Infinity, signal) } finally { bot.removeListener('physicsTick', tick) }
  return end
}

const walk = (bot, { x, y, z }, signal) => go(bot, [x, y, z], signal)

/** The walk to a cell, on a way of `most` cells at most. */
async function go (bot, to, signal, most = Infinity) {
  const [x, y, z] = to; const view = new View(bot); const begin = point(bot.entity.position)
  if (far(begin, [x + 0.5, y, z + 0.5]) > FAR) return ['refused', 'too_far', {}]
  if (!view.block(...to)) return ['refused', 'not_loaded', {}]
  if (!view.sees(to) && !view.sees([x, y + 1, z])) return ['refused', 'not_in_sight', {}]
  if (view.floor(...to) === null) return ['refused', 'no_floor', {}]
  if (!view.safeCell(...to)) return ['refused', 'not_safe', {}]
  const [start] = view.starts()
  if (!start) return ['refused', 'no_start', {}]
  const way = view.way(start, to)
  if (!way) return ['refused', 'no_way', {}]
  if (way.length > most) return ['refused', 'too_long', {}]
  let stop
  try {
    stop = await follow(bot, way, { x: begin[0], z: begin[2] }, signal)
    await until(() => bot.entity.onGround && speed(bot) < 0.01, 1500, signal)
    await sleep(100, undefined, { signal }) // the last move goes out with the next tick
  } finally { if (!signal.aborted) bot.clearControlStates() } // at the end of the visit she sneaks: session.mjs
  if (!await confirmed(bot, signal)) return ['unknown', 'no_confirmation', {}]
  const data = state(bot)
  if (!stop && same(data.cell, to) && !new View(bot).touches(bot.entity.position)) return ['ok', '', data]
  return [far(begin, point(bot.entity.position)) > 0.3 ? 'partial' : 'refused', stop || 'not_there', data]
}

/** Call `read` each time that the server sends a block for this cell. The result ends that. */
function watch (client, cell, read) {
  const [x, y, z] = cell
  const one = ({ location: at }) => { if (same(point(at), cell)) read() }
  const many = ({ chunkCoordinates: at, records }) => {
    const low = (x & 15) << 8 | (z & 15) << 4 | (y & 15)
    if (same(point(at), cell.map(n => n >> 4)) && records.some(record => (record & 0xfff) === low)) read()
  }
  client.on('block_change', one); client.on('multi_block_change', many)
  return () => { client.removeListener('block_change', one); client.removeListener('multi_block_change', many) }
}

async function dig (bot, { x, y, z, block: name }, signal, left) {
  const cell = [x, y, z]; const view = new View(bot); const block = view.block(...cell)
  if (SUBSTITUTES.has(name)) return ['refused', 'ambiguous', {}]
  if (!block) return ['refused', 'not_loaded', {}]
  // The name of a block is only for one that she sees, so this comes first.
  if (near(view.eye, cell) > REACH) return ['refused', 'too_far', {}]
  if (!view.sees(cell)) return ['refused', 'not_in_sight', {}]
  if (block.name !== name) return ['refused', 'other_block', { now: block.name }]
  if (keeps(bot, cell)) return ['refused', 'kept', {}]
  if (!block.diggable || WET.has(name)) return ['refused', 'cannot_dig', {}]
  const danger = () => {
    const now = new View(bot); const under = y - feet(bot)[1]
    const covers = columns(bot.entity.position).some(([cx, cz]) => cx === x && cz === z)
    if (covers && block.shapes.length && (under === 0 || under === -1)) return 'under_her'
    // The hole lets a fluid out. A loose block above falls into it, and a stalactite below falls, possibly on her.
    const beside = AROUND.map(([dx, dy, dz]) => now.block(x + dx, y + dy, z + dz))
    const loose = () => FALLS.test(beside[0].name) || beside[1].name === 'pointed_dripstone'
    return wet(block) || beside.some(other => !other || wet(other)) || loose() ? 'not_safe' : ''
  }
  let why = danger()
  if (why) return ['refused', why, {}]
  const time = bot.digTime(block); const wait = Math.max(CONFIRM_MS, time / 2)
  if (!Number.isFinite(time)) return ['refused', 'cannot_dig', {}]
  if (time + wait > left()) return ['refused', 'too_slow', {}]

  // The library sets the cell to air by itself when its time is over. Only these packets are from the server.
  let sent = null; let finished = false; let broken = false; let handled = false
  const read = () => {
    sent = bot.blockAt(block.position, false)?.name ?? null
    broken ||= finished && (AIR.has(sent) || WET.has(sent))
  }
  const ack = () => { handled = true }
  const client = bot._client; const unwatch = watch(client, cell, read)
  client.on('acknowledge_player_digging', ack)
  try {
    const other = () => sent !== null && sent !== name
    // What the server sent before her last hit is not from her: another cause changed the cell, and she stops.
    const ended = () => { finished = true; handled = false; if (sent === name) sent = null }
    let over = false
    bot.dig(block, true).then(ended, ended).then(() => { over = true })
    await until(() => over || other() || (!finished && (why = danger())), Infinity, signal)
    if (!finished) { bot.stopDigging(); return other() ? ['refused', 'other_block', { now: sent }] : ['refused', why, {}] }
    if (await until(() => broken, wait, signal)) return ['ok', '', { cell, was: name, now: sent }]
    if (other()) return ['refused', 'other_block', { now: sent }]
  } finally {
    unwatch(); client.removeListener('acknowledge_player_digging', ack)
  }
  if (!handled && sent !== name) return ['unknown', 'no_confirmation', {}]
  bot._updateBlockState(block.position, block.stateId)
  return ['refused', 'not_broken', { now: name }]
}

/** The items on the ground that she sees, NEAR blocks from `from` at most, the nearest one first. */
function drops (bot, from) {
  const view = new View(bot); const me = point(bot.entity.position)
  return Object.values(bot.entities).filter(drop => drop.name === 'item' && drop.metadata[ITEM_DATA]).map(drop => {
    const at = point(drop.position); const middle = [at[0], at[1] + 0.125, at[2]]; const cell = middle.map(Math.floor)
    return { id: drop.id, at, cell, aim: middle.map((n, i) => n - cell[i]), item: drop.getDroppedItem() }
  }).filter(({ at, cell, aim }) => far(at, from) <= NEAR && view.sees(cell, [aim]))
    .sort((a, b) => far(a.at, me) - far(b.at, me))
}

/** Walk to a cell from which she takes this item: its own, or one beside it, 2 lower at most. */
async function fetchDrop (bot, { id, at, cell: [x, y, z] }, most, signal) {
  const view = new View(bot); const away = ([cx, , cz]) => Math.hypot(cx + 0.5 - at[0], cz + 0.5 - at[2])
  const beside = [0, -1, -2].flatMap(dy => SIDES.map(([dx, dz]) => [x + dx, y + dy, z + dz])).sort((a, b) => away(a) - away(b))
  let ways = 0
  for (const cell of [[x, y, z], ...beside]) {
    if (view.floor(...cell) === null || !view.safeCell(...cell)) continue
    const [status, reason] = await go(bot, cell, signal, most)
    if (status === 'ok') await until(() => !bot.entities[id], PICKUP_MS, signal)
    if (reason === 'no_way' && ++ways < NO_WAYS) continue
    if (reason !== 'not_in_sight') return [status, reason]
  }
  return ['refused', 'not_reached']
}

async function collect (bot, _, signal, left) {
  const from = point(bot.entity.position); const had = carried(bot)
  const { inventoryStart, inventoryEnd } = bot.inventory
  const seen = new Set(); const tried = new Set(); let why = ''; let owed = false; let moved = false
  const room = item => {
    const fits = slot => slot?.type === item.type && slot.count < slot.stackSize
    return bot.inventory.slots.slice(inventoryStart, inventoryEnd).some(slot => !slot || fits(slot)) || fits(bot.inventory.slots[OFFHAND])
  }
  // The server tells that she took a thing, and sends her bag after that. An orb of experience does not go in the bag.
  const took = ({ collectorEntityId: who, collectedEntityId: what }) => {
    if (who === bot.entity.id && bot.entities[what]?.name === 'item') owed = true
  }
  const paid = () => { owed = false }
  bot._client.on('collect', took); bot.inventory.on('updateSlot', paid)
  try {
    while (true) {
      const lying = drops(bot, from)
      for (const { id } of lying) seen.add(id)
      const next = lying.find(({ id }) => !tried.has(id))
      if (!next) break
      const most = Math.floor((left() - SPARE_MS) / SLOW_MS)
      if (tried.size >= ITEMS) { why = 'limit'; break }
      tried.add(next.id)
      if (room(next.item)) {
        const before = point(bot.entity.position)
        const [status, reason] = await fetchDrop(bot, next, most, signal)
        moved ||= far(before, point(bot.entity.position)) > 0.3
        if (status === 'unknown') return [status, reason, {}]
        if (reason === 'too_long') why = 'limit'
        if (['way_changed', 'blocked', 'not_there'].includes(reason)) { why = reason; break }
      }
      if (!room(next.item)) why = 'full_bag'
      await sleep(20, undefined, { signal }) // the frames of the server come in, also when she goes nowhere
    }
    if (!seen.size) return ['refused', 'nothing_near', {}]
    if (!await until(() => !owed, CONFIRM_MS, signal)) return ['unknown', 'no_confirmation', {}]
  } finally { bot._client.removeListener('collect', took); bot.inventory.removeListener('updateSlot', paid) }
  const data = state(bot)
  const more = Object.entries(data.bag).map(([name, n]) => [name, n - (had[name] ?? 0)]).filter(([, n]) => n > 0)
  // Names with no count: when only a part of a stack fits, the server does not tell how many are left.
  const rest = [...new Set([...seen].map(id => bot.entities[id]?.getDroppedItem()?.name).filter(Boolean))]
  data.gained = Object.fromEntries(more)
  data.left = rest.slice(0, VIEW.kinds); data.more = Math.max(0, rest.length - VIEW.kinds)
  if (more.length && !rest.length) return ['ok', '', data]
  return [more.length || moved ? 'partial' : 'refused', why || (rest.length ? 'not_reached' : 'gone'), data]
}

/** Her box, or the one of another entity, is in this cell. */
function covers ({ position, name, width = 0, height = 0 }, cell) {
  const hangs = HANGS[name]; const p = point(position); const wide = (hangs ?? width / 2) - 1e-6
  const low = [p[0] - wide, p[1] - (hangs ?? 0), p[2] - wide]
  const high = [p[0] + wide, p[1] + (hangs ?? height), p[2] + wide]
  return cell.every((n, i) => low[i] < n + 1 && high[i] > n)
}

/** A line from her eyes comes through this cell to the block beside it: where it ends, in the cell. */
function aimAt (view, cell, side) {
  const k = side.findIndex(n => n); const aims = AIMS.map(aim => aim.map((n, i) => i === k ? 0.5 + 0.499 * side[k] : n))
  return aims.find(aim => far(view.eye, cell.map((n, i) => n + aim[i])) <= REACH && view.sees(cell, [aim]))
}

/** The same place on the side of the block, for the click. */
const onSide = (aim, side) => aim.map((n, i) => side[i] ? 0.5 - side[i] / 2 : n)

/** Why this cell cannot take a block now, or the side of the block that she clicks for it. */
function spot (bot, cell) {
  const view = new View(bot); const block = view.block(...cell); const { eye } = view
  const no = (why, data = {}) => ({ refusal: ['refused', why, data] })
  if (bot.currentWindow) return no('window_open') // the numbers of its slots are not the ones of her bag
  if (!block) return no('not_loaded')
  if (near(eye, cell) > REACH) return no('too_far')
  if (!view.sees(cell)) return no('not_in_sight')
  // Air only: a plant or a layer of snow would go away, and she did not name it.
  if (!AIR.has(block.name)) return no('not_free', { now: block.name })
  if ([bot.entity, ...Object.values(bot.entities)].some(entity => covers(entity, cell))) return no('covered')
  const beside = AROUND.map(side => [side, view.block(...cell.map((n, i) => n + side[i]))])
  if (beside.some(([, other]) => other?.name === 'cactus')) return no('not_safe') // it breaks beside a block
  if (['farmland', 'dirt_path'].includes(beside[1][1]?.name)) return no('not_safe') // it becomes dirt below a block
  for (const [side, base] of beside) {
    if (!base || !full(base)) continue
    const aim = aimAt(view, cell, side)
    if (aim) return { base, side, aim, was: block.name }
  }
  return no('no_neighbour')
}

/** A block that fills its cell and has one state, or only the axis that the side of the click gives (a log): nothing in it
 * depends on her direction, and it takes no second cell. */
function plain (bot, name) {
  const kind = bot.registry.blocksByName[name]
  return !!kind && !!kind.states?.every(state => state.name === 'axis') && full(kind) && !FALLS.test(name) && !NOT_PLACED.has(name)
}

/** Why no cell can take a block with this name, or ''. */
const unfit = (bot, name) => SUBSTITUTES.has(name) ? 'ambiguous' : plain(bot, name) ? '' : 'cannot_place'

/** Take this item in her hand. True when the server handled it. */
async function hold (bot, { slot }, signal) {
  const { hotbarStart } = bot.inventory
  if (slot < hotbarStart) {
    const to = bot.inventory.firstEmptyHotbarSlot() ?? hotbarStart + bot.quickBarSlot
    await settled(bot.clickWindow(slot, to - hotbarStart, 2), signal) // one swap: an end of the visit leaves nothing between
    slot = to
  }
  bot.setQuickBarSlot(slot - hotbarStart)
  return await confirmed(bot, signal)
}

async function place (bot, { x, y, z, block: name }, signal, left) {
  const cell = [x, y, z]; const never = unfit(bot, name)
  if (never) return ['refused', never, {}]
  const items = bot.inventory.items().filter(item => item.name === name)
  if (!items.length) return ['refused', 'not_in_bag', {}]
  const first = spot(bot, cell)
  if (first.refusal) return first.refusal
  if (left() < 3 * CONFIRM_MS + TICKS_MS + 1000) return ['refused', 'too_slow', {}]
  // The slots of the hand are the last ones.
  const item = items.find(item => item === bot.heldItem) ?? items.at(-1)
  if (!await hold(bot, item, signal)) return ['unknown', 'no_confirmation', {}]
  const { heldItem } = bot
  if (heldItem?.name !== name) return ['refused', 'not_in_hand', {}]

  const { slot, count } = heldItem; let sent = null; let axis; let paid = false; let handled = false; let mine = Infinity
  const pay = (at, _, now) => { if (at === slot && (now?.count ?? 0) < count) paid = true }
  const ack = ({ sequenceId }) => { if (sequenceId >= mine) handled = true } // not the answer to an earlier dig
  const client = bot._client; const unwatch = watch(client, cell, () => {
    const block = new View(bot).block(...cell); sent = block?.name ?? null; axis = block?.getProperties().axis
  })
  client.on('acknowledge_player_digging', ack); bot.inventory.on('updateSlot', pay)
  try {
    // With a block in her hand, a click of a player that sneaks opens no container and uses no door or button.
    bot.setControlState('sneak', true)
    const { refusal, base, side, aim, was } = spot(bot, cell) // the world changed while the server answered
    if (refusal) return refusal
    mine = bot._nextSequence() + 1; sent = null
    const Vec3 = base.position.constructor; const delta = new Vec3(...onSide(aim, side))
    await bot._genericPlace(base, new Vec3(...side.map(n => -n)), { delta, forceLook: true, swingArm: 'right' })
    await until(() => sent === name ? paid : handled, CONFIRM_MS, signal)
    if (sent === name && paid) return ['ok', '', { cell, was, now: sent, ...(axis && { axis }) }]
    // The server can put it in another cell: when another player takes the block that she clicks. Then only her hand tells.
    if (handled) await sleep(TICKS_MS, undefined, { signal })
    const sure = handled && await confirmed(bot, signal)
    return sure && !paid && sent !== name ? ['refused', 'not_placed', { now: sent ?? was }] : ['unknown', 'no_confirmation', {}]
  } finally {
    if (!signal.aborted) bot.clearControlStates()
    unwatch()
    client.removeListener('acknowledge_player_digging', ack); bot.inventory.removeListener('updateSlot', pay)
  }
}

/** Fill a row, a wall or a floor between two corners from where she stands: one `place` after the other, and each refusal of
 * a `place` ends it. A cell that shows this block is done, so the same request goes on with the rest. */
async function build (bot, { x, y, z, to_x: toX, to_y: toY, to_z: toZ, block }, signal, left) {
  const from = [x, y, z]; const to = [toX, toY, toZ]; const [a, b, c] = from.map((n, i) => Math.abs(n - to[i]) + 1)
  if (![a, b, c].includes(1)) return ['refused', 'not_flat', {}]
  if (a * b * c > CELLS) return ['refused', 'too_many', {}]
  const never = unfit(bot, block)
  if (never) return ['refused', never, {}]
  const low = from.map((n, i) => Math.min(n, to[i])); const { eye } = new View(bot); let rest = []
  for (let i = 0; i < a; i++) for (let j = 0; j < b; j++) for (let k = 0; k < c; k++) rest.push([low[0] + i, low[1] + j, low[2] + k])
  // The lowest first, then the farthest: a near block can hide a cell behind it.
  const away = cell => far(eye, cell.map(n => n + 0.5)); rest.sort((p, q) => p[1] - q[1] || away(q) - away(p))
  let placed = 0; let had = 0; let why = ''
  while (!why) {
    const view = new View(bot); const count = rest.length
    // Only a block that `look` can show her, or in reach: a count of the others tells what is in the ground, or far away.
    const known = cell => (inView(bot, cell) || near(eye, cell) <= REACH) && view.sees(cell)
    rest = rest.filter(cell => view.block(...cell)?.name !== block || !known(cell)); had += count - rest.length
    let next = null; let skipped = ''
    for (const cell of rest) {
      const { refusal } = spot(bot, cell)
      if (!refusal) { next = cell; break }
      skipped ||= refusal[1]
    }
    if (!next) { why = skipped; break }
    const [status, reason, data] = await place(bot, { x: next[0], y: next[1], z: next[2], block }, signal, left)
    if (status === 'unknown') return [status, reason, data]
    if (status === 'ok') { placed++; rest = rest.filter(cell => cell !== next) } else if (data.now !== block) why = reason // else another player put it
  }
  return [!rest.length ? 'ok' : placed ? 'partial' : 'refused', why, { block, placed, had, undone: rest.length }]
}

/** The server puts this item on this stack. A name of its own or another component keeps two stacks apart. */
const merges = (slot, item) => slot.type === item.type && slot.count < slot.stackSize && !slot.components?.length && !item.components?.length

/** Why an action stops half-way. */
class Stop extends Error { constructor (why, data = {}) { super(why); this.data = data } }

/** The recipe of the library for this item that lacks the least, or a refusal. The server can know other recipes. */
function plan (bot, { item, count }) {
  const { items, itemsByName, recipes } = bot.registry; const no = why => ({ refusal: ['refused', why, {}] })
  if (!Object.hasOwn(itemsByName, item) || count < 1 || count > MOST) return no('bad_args')
  if (SUBSTITUTES.has(item)) return no('ambiguous')
  const known = recipes[itemsByName[item].id] ?? []
  if (!known.length) return no('no_recipe')
  const bag = counts(bot.inventory.items())
  const all = known.map(({ inShape, ingredients = [], result }) => {
    const side = ingredients.length > 4 ? 3 : 2
    const rows = inShape ?? Array.from({ length: Math.ceil(ingredients.length / side) }, (_, y) => ingredients.slice(y * side, (y + 1) * side))
    const table = rows.length > 2 || rows.some(row => row.length > 2); const wide = table ? 3 : 2
    const cells = rows.flatMap((row, y) => row.map((id, x) => ({ name: items[id]?.name, slot: 1 + x + y * wide }))).filter(({ name }) => name)
    const times = Math.ceil(count / result.count)
    // An item that is its own ingredient is necessary one time: the first copy serves for the next one.
    const needs = counts(cells.map(({ name }) => ({ name, count: name === item ? 1 : times })))
    const missing = Object.fromEntries(Object.entries(needs).map(([name, n]) => [name, n - (bag[name] ?? 0)]).filter(([, n]) => n > 0))
    return { cells, table, needs, missing, makes: times * result.count, lacks: Object.values(missing).reduce((a, b) => a + b, 0) }
  }).filter(({ needs }) => !Object.keys(needs).some(name => SUBSTITUTES.has(name)))
  return all.sort((a, b) => a.lacks - b.lacks || a.table - b.table)[0] ?? no('ambiguous')
}

const told = (bot, { needs, missing, makes, table }) => ({ needs, missing, makes, table: !table ? 'none' : tableNear(bot) ? 'near' : 'missing' })

function recipe (bot, args) {
  const found = plan(bot, args)
  return found.refusal ?? ['ok', '', told(bot, found)]
}

/** A crafting table that she reaches and sees, and the side for the click. */
function tableNear (bot) {
  const view = new View(bot); const [x, y, z] = view.eye.map(Math.floor); const five = Array.from({ length: 11 }, (_, i) => i - 5)
  for (const i of five) for (const j of five) for (const k of five) {
    const table = view.block(x + i, y + j, z + k)
    if (table?.name !== TABLE) continue
    for (const side of AROUND) {
      const cell = [x + i - side[0], y + j - side[1], z + k - side[2]] // the line comes through this cell
      const aim = view.block(...cell)?.shapes.length === 0 && aimAt(view, cell, side)
      if (aim) return { table, side, aim }
    }
  }
  return null
}

/** Open the table. Her hand can hold a block, so she must not sneak. */
async function openTable (bot, signal) {
  bot.clearControlStates(); await sleep(TICKS_MS, undefined, { signal })
  const found = tableNear(bot)
  if (!found) throw new Stop('no_table')
  const { table, side, aim } = found; const Vec3 = table.position.constructor; const delta = new Vec3(...onSide(aim, side))
  let window = null; const on = opened => { window = opened }
  bot.on('windowOpen', on)
  try {
    await bot.lookAt(table.position.plus(delta), true)
    bot.activateBlock(table, new Vec3(...side.map(n => -n)), delta).catch(() => {})
    await until(() => window, CONFIRM_MS, signal)
  } finally { bot.removeListener('windowOpen', on) }
  if (window?.type !== 'minecraft:crafting') throw new Stop('not_opened')
  return window
}

/** One click. The server gets a wrong `stateId`, so it sends all slots and the cursor after the click: nothing is a guess
 * of the library. `done` looks at them. `until` looks each 20 ms: Paper kicks a client that sends 500 packets in 7 seconds. */
async function click (bot, { id }, [slot, mouseButton, mode], done, signal) {
  let is = false; const on = () => { is ||= done() }
  bot.on(`setWindowItems:${id}`, on)
  try {
    bot._client.write('window_click', { windowId: id, stateId: -1, slot, mouseButton, mode, changedSlots: [], cursorItem: undefined })
    return await until(() => is, CONFIRM_MS, signal)
  } finally { bot.removeListener(`setWindowItems:${id}`, on) }
}

/** Close the window. The server then puts what is in the field and on the cursor in the bag, and she reads the bag. */
export async function tidy (bot, signal) {
  for (let i = 0; i < 2; i++) { // a window that opened late needs the second one
    if (bot.currentWindow) bot.closeWindow(bot.currentWindow)
    bot._client.write('close_window', { windowId: 0 }) // also after another window: the field of her bag stays full below it
    const nothing = [-999, 2, 5] // the end of a drag that did not start
    const answers = await Promise.all([click(bot, bot.inventory, nothing, () => true, signal), confirmed(bot, signal)])
    if (answers.includes(false)) return false
    if (!bot.currentWindow) return true
  }
  return false
}

/** Make the recipe one time. `step` does one click or throws a Stop. */
async function make (window, { cells }, item, step, { gained, used, lost }) {
  const { slots, inventoryStart: start, inventoryEnd: end } = window
  const inBag = () => slots.slice(start, end).reduce((n, slot) => n + (slot?.name === item ? slot.count : 0), 0)
  const add = (to, name, n) => { if (n) to[name] = (to[name] ?? 0) + n }
  const find = test => slots.findIndex((slot, i) => i >= start && i < end && test(slot))
  for (const name of new Set(cells.map(cell => cell.name))) {
    let from = -1
    for (const { slot } of cells.filter(cell => cell.name === name)) {
      if (!window.selectedItem) {
        from = find(slot => slot?.name === name)
        if (from < 0) throw new Stop('missing')
        await step([from, 0, 0], () => window.selectedItem?.name === name)
      }
      await step([slot, 1, 0], () => slots[slot]?.name === name)
    }
    while (window.selectedItem) { // the rest goes back to its slot
      const { name, count } = window.selectedItem
      const to = !slots[from] ? from : find(slot => !slot || merges(slot, window.selectedItem))
      if (to < 0) throw new Stop('full_bag')
      await step([to, 0, 0], () => window.selectedItem?.name !== name || window.selectedItem.count !== count)
    }
  }
  const offer = slots[0]
  if (offer?.name !== item) throw new Stop(offer ? 'other_result' : 'no_result', { offered: offer?.name ?? null })
  const { count, stackSize } = offer
  const room = slots.slice(start, end).reduce((n, slot) => n + (!slot ? stackSize : merges(slot, offer) ? stackSize - slot.count : 0), 0)
  if (room < count) throw new Stop('full_bag')
  const before = inBag()
  await step([0, 0, 1], () => cells.some(({ name, slot }) => slots[slot]?.name !== name))
  // Another cause can put things in the bag at the same time. So the field tells what she used, and the offer is the most that came.
  const came = Math.min(count, Math.max(0, inBag() - before)); add(gained, item, came)
  for (const { name, slot } of cells) {
    const rest = slots[slot]
    if (rest?.name === name) continue
    add(used, name, 1); if (rest) add(gained, rest.name, rest.count)
  }
  if (came < count) { lost.push(item); throw new Stop('dropped') }
  for (const { slot } of cells) if (slots[slot]) await step([slot, 0, 1], () => !slots[slot]) // an empty bucket stays there
}

async function craft (bot, { item, count }, signal, left) {
  if (bot.currentWindow) return ['refused', 'window_open', {}]
  if (left() < 2 * CONFIRM_MS + END_MS) return ['refused', 'too_slow', {}]
  if (!await tidy(bot, signal)) return ['unknown', 'no_confirmation', {}]
  const found = plan(bot, { item, count })
  if (found.refusal) return found.refusal
  if (found.lacks) return ['refused', 'missing', told(bot, found)]
  const had = carried(bot); const did = { gained: {}, used: {}, lost: [] }; let moved = false; let asked = false; let stop = null
  try {
    const window = found.table ? await openTable(bot, signal) : bot.inventory
    const step = async (what, done) => {
      if (left() < END_MS) throw new Stop('too_slow') // this click, and the end
      moved = true; asked = !what[0]
      if (!await click(bot, window, what, done, signal)) {
        throw new Stop((bot.currentWindow ?? bot.inventory) === window ? 'not_moved' : 'window_changed')
      }
      asked = false
    }
    while ((did.gained[item] ?? 0) < count) await make(window, found, item, step, did)
  } catch (error) { if (!(error instanceof Stop)) throw error; stop = error }
  // A click on the result with no answer: it can be done or not.
  if (!await tidy(bot, signal) || asked) return ['unknown', 'no_confirmation', {}]
  const now = carried(bot); const { gained, used } = did
  // What the field or the cursor had and the bag did not take back.
  const short = Object.keys({ ...had, ...gained }).filter(name => (now[name] ?? 0) < (had[name] ?? 0) + (gained[name] ?? 0) - (used[name] ?? 0))
  const lost = [...new Set([...did.lost, ...short])]; const data = { ...state(bot), gained, used, lost, ...stop?.data }
  if (!stop && !lost.length) return ['ok', '', data]
  return [moved || lost.length ? 'partial' : 'refused', stop?.message ?? 'dropped', data]
}

const CELL = { x: 'int', y: 'int', z: 'int' }
const BLOCK = { ...CELL, block: 'string' }
const ITEM = { item: 'string', count: 'int' }
const CORNERS = { ...BLOCK, to_x: 'int', to_y: 'int', to_z: 'int' }
const ACTIONS = { look: [look, {}], walk: [walk, CELL], dig: [dig, BLOCK], collect: [collect, {}], place: [place, BLOCK],
  build: [build, CORNERS], recipe: [recipe, ITEM], craft: [craft, ITEM] }

/** One action. `left` gives the milliseconds to the deadline. */
export async function act (bot, { name, args }, signal, left) {
  if (!Object.hasOwn(ACTIONS, name)) return ['refused', 'unknown_action', {}]
  const [run, wants] = ACTIONS[name]
  const kind = value => Number.isSafeInteger(value) ? 'int' : typeof value
  const keys = Object.keys(args)
  if (keys.length !== Object.keys(wants).length || keys.some(key => !Object.hasOwn(wants, key) || kind(args[key]) !== wants[key])) {
    return ['refused', 'bad_args', {}]
  }
  return await run(bot, args, signal, left)
}
