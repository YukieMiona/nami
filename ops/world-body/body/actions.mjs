// What the body can do in the world: look, walk and dig. An action gives [status, reason, data] (../README.md).
// The server decides what happened: a walk ends with a question that the server answers after all moves, and a dig is
// `ok` only when the server sent air or a fluid for the cell after her last hit.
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
const VIEW = { side: 10, down: 4, up: 5, kinds: 40 }

const AIR = new Set(['air', 'cave_air', 'void_air'])
const WET = new Set(['water', 'lava', 'bubble_column', 'kelp', 'kelp_plant', 'seagrass', 'tall_seagrass'])
// Not near her. The last three can stand for a newer block that hurts or breaks.
const UNSAFE = new Set(['powder_snow', 'fire', 'soul_fire', 'cobweb', 'sweet_berry_bush', 'wither_rose', 'magma_block',
  'campfire', 'soul_campfire', 'cactus', 'nether_portal', 'end_portal', 'end_gateway', 'tripwire', 'big_dripleaf',
  'pointed_dripstone', 'frosted_ice', 'end_stone'])
const SLIDES = new Set(['ice', 'packed_ice', 'blue_ice', 'slime_block']) // she does not stop on these
const FALLS = /(^|_)(sand|gravel|concrete_powder|anvil|dragon_egg|scaffolding)$/
const AIMS = [[0.5, 0.5, 0.5], [0.5, 0.95, 0.5], [0.5, 0.05, 0.5], [0.05, 0.5, 0.5], [0.95, 0.5, 0.5], [0.5, 0.5, 0.05], [0.5, 0.5, 0.95]]
const SIDES = [[1, 0], [-1, 0], [0, 1], [0, -1]]
const AROUND = [[0, 1, 0], [0, -1, 0], ...SIDES.map(([dx, dz]) => [dx, 0, dz])]

const same = (a, b) => a.every((n, i) => n === b[i])
const point = p => [p.x, p.y, p.z]
const middle = ([x, , z]) => ({ x: x + 0.5, z: z + 0.5 })
const round = n => Math.round(n * 100) / 100
const far = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2])
const feet = bot => { const p = bot.entity.position; return [Math.floor(p.x), Math.floor(p.y + 0.2), Math.floor(p.z)] }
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
  sees (cell) {
    const eye = this.eye.map((n, i) => n + (i + 1) * 1e-5) // a line through the edge of two blocks must meet one of them
    return AIMS.some(aim => {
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
      return !!block && !block.shapes.some(s => s.every((n, i) => n === (i < 3 ? 0 : 1)))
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

/** Her place and her state. Names of the game only: no text that a player or the server wrote. */
export function state (bot) {
  const bag = {}
  for (const item of bot.inventory.items()) bag[item.name] = (bag[item.name] ?? 0) + item.count
  return {
    at: point(bot.entity.position).map(round), cell: feet(bot), health: round(bot.health), food: bot.food,
    time: bot.time.timeOfDay ?? null, hand: bot.heldItem?.name ?? null, bag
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

function look (bot) {
  const view = new View(bot); const [x, y, z] = feet(bot); const cells = []; const kinds = new Map()
  const { side, down, up } = VIEW
  for (let i = -side; i <= side; i++) for (let j = -down; j <= up; j++) for (let k = -side; k <= side; k++) cells.push([x + i, y + j, z + k])
  const near = cell => far(view.eye, cell.map(n => n + 0.5))
  for (const at of cells.sort((a, b) => near(a) - near(b))) {
    const name = view.block(...at)?.name
    if (!name || AIR.has(name) || !view.bare(at) || !view.sees(at)) continue
    if (kinds.has(name)) kinds.get(name).count++
    else kinds.set(name, { name, at, count: 1, sure: !SUBSTITUTES.has(name) })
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

async function walk (bot, { x, y, z }, signal) {
  const to = [x, y, z]; const view = new View(bot); const begin = point(bot.entity.position)
  if (far(begin, [x + 0.5, y, z + 0.5]) > FAR) return ['refused', 'too_far', {}]
  if (!view.block(...to)) return ['refused', 'not_loaded', {}]
  if (!view.sees(to) && !view.sees([x, y + 1, z])) return ['refused', 'not_in_sight', {}]
  if (view.floor(...to) === null) return ['refused', 'no_floor', {}]
  if (!view.safeCell(...to)) return ['refused', 'not_safe', {}]
  const [start] = view.starts()
  if (!start) return ['refused', 'no_start', {}]
  const way = view.way(start, to)
  if (!way) return ['refused', 'no_way', {}]
  let stop
  try {
    stop = await follow(bot, way, { x: begin[0], z: begin[2] }, signal)
    await until(() => bot.entity.onGround && speed(bot) < 0.01, 1500, signal)
    await sleep(100, undefined, { signal }) // the last move goes out with the next tick
  } finally { bot.clearControlStates() }
  if (!await confirmed(bot, signal)) return ['unknown', 'no_confirmation', {}]
  const data = state(bot)
  if (!stop && same(data.cell, to) && !new View(bot).touches(bot.entity.position)) return ['ok', '', data]
  return [far(begin, point(bot.entity.position)) > 0.3 ? 'partial' : 'refused', stop || 'not_there', data]
}

async function dig (bot, { x, y, z, block: name }, signal, left) {
  const cell = [x, y, z]; const view = new View(bot); const block = view.block(...cell)
  if (!block) return ['refused', 'not_loaded', {}]
  if (block.name !== name) return ['refused', 'other_block', { now: block.name }]
  if (SUBSTITUTES.has(name)) return ['refused', 'ambiguous', {}]
  if (!block.diggable || WET.has(name)) return ['refused', 'cannot_dig', {}]
  if (far(view.eye, view.eye.map((n, i) => Math.min(Math.max(n, cell[i]), cell[i] + 1))) > REACH) return ['refused', 'too_far', {}]
  if (!view.sees(cell)) return ['refused', 'not_in_sight', {}]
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
  const one = ({ location: at }) => { if (same(point(at), cell)) read() }
  const many = ({ chunkCoordinates: at, records }) => {
    const low = (x & 15) << 8 | (z & 15) << 4 | (y & 15)
    if (same(point(at), cell.map(n => n >> 4)) && records.some(record => (record & 0xfff) === low)) read()
  }
  const ack = () => { handled = true }
  const client = bot._client
  client.on('block_change', one); client.on('multi_block_change', many); client.on('acknowledge_player_digging', ack)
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
    client.removeListener('block_change', one); client.removeListener('multi_block_change', many)
    client.removeListener('acknowledge_player_digging', ack)
  }
  if (!handled && sent !== name) return ['unknown', 'no_confirmation', {}]
  bot._updateBlockState(block.position, block.stateId)
  return ['refused', 'not_broken', { now: name }]
}

const CELL = { x: 'int', y: 'int', z: 'int' }
const ACTIONS = { look: [look, {}], walk: [walk, CELL], dig: [dig, { ...CELL, block: 'string' }] }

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
