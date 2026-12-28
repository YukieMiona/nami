// What the body can do in the world: look, walk and dig. An action gives [status, reason, data] (../README.md).
// The server decides what happened: a walk ends with a question that the server answers after all moves, and a dig is
// `ok` only when the server sent another block for the cell.
import { setTimeout as sleep } from 'node:timers/promises'
import { SUBSTITUTES } from './substitutes.mjs'

const REACH = 4.5
const FAR = 32 // the longest walk, in blocks
const DROP = 3
const NODES = 6000 // the path search stops after this many cells
const STEP_MS = 3000
const CONFIRM_MS = 3000
const VIEW = { side: 10, down: 4, up: 5, kinds: 40 }

const AIR = new Set(['air', 'cave_air', 'void_air'])
const WET = new Set(['water', 'lava', 'bubble_column', 'kelp', 'kelp_plant', 'seagrass', 'tall_seagrass'])
// Not for her feet, her head or the ground under her. The last three can stand for a newer block that hurts or breaks.
const UNSAFE = new Set(['powder_snow', 'fire', 'soul_fire', 'cobweb', 'sweet_berry_bush', 'wither_rose', 'magma_block',
  'campfire', 'soul_campfire', 'cactus', 'nether_portal', 'end_portal', 'end_gateway', 'tripwire', 'big_dripleaf',
  'pointed_dripstone', 'frosted_ice', 'end_stone'])
const AIMS = [[0.5, 0.5, 0.5], [0.5, 0.95, 0.5], [0.5, 0.05, 0.5], [0.05, 0.5, 0.5], [0.95, 0.5, 0.5], [0.5, 0.5, 0.05], [0.5, 0.5, 0.95]]
const SIDES = [[1, 0], [-1, 0], [0, 1], [0, -1]]
const AROUND = [[0, 1, 0], [0, -1, 0], ...SIDES.map(([dx, dz]) => [dx, 0, dz])]

const same = (a, b) => a.every((n, i) => n === b[i])
const point = p => [p.x, p.y, p.z]
const round = n => Math.round(n * 100) / 100
const far = (a, b) => Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2])
const feet = bot => { const p = bot.entity.position; return [Math.floor(p.x), Math.floor(p.y + 0.2), Math.floor(p.z)] }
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
    const eye = this.eye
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
    return !!block && !block.shapes.length && !WET.has(block.name) && !block.isWaterlogged && !UNSAFE.has(block.name)
  }

  /** The height that her feet have in this cell, or null when she cannot stand there. */
  floor (x, y, z) {
    const height = block => { // of a block as wide as the cell
      if (!block || UNSAFE.has(block.name) || block.isWaterlogged) return 0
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

  /** The cells of the shortest safe way, or null. It goes up 1 block at most, and down DROP. */
  way (from, to) {
    const start = { cell: from, floor: this.floor(...from) ?? this.bot.entity.position.y }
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
          if (floor === null || floor - here.floor > 1.1 || here.floor - floor > DROP) continue
          if (dy === 1 && !this.open(x, y + 2, z)) continue
          let free = true
          for (let h = y + 1; h > cell[1] + 1; h--) free &&= this.open(cell[0], h, cell[2])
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

/** One step to the next cell. It gives the reason that stopped it, or ''. */
async function step (bot, before, next, signal) {
  if (new View(bot).floor(...next.cell) !== next.floor) return 'way_changed'
  const rise = next.floor - before.floor; let fell = false
  const there = await until(() => {
    const p = bot.entity.position; const dx = next.cell[0] + 0.5 - p.x; const dz = next.cell[2] + 0.5 - p.z; const away = Math.hypot(dx, dz)
    fell = p.y < Math.min(before.floor, next.floor) - 1
    if (fell || (away < 0.25 && Math.abs(p.y - next.floor) < 0.3)) return true
    bot.look(Math.atan2(-dx, -dz), 0, true)
    // In the air she slows down late, so she goes over an edge slowly, and turns back when she goes too far.
    const { x, z } = bot.entity.velocity
    bot.setControlState('forward', away > 0.15 && (rise > -0.6 || speed(bot) < 0.08 || x * dx + z * dz < 0))
    bot.setControlState('jump', rise > 0.6 && p.y < next.floor - 0.3)
    return false
  }, STEP_MS, signal)
  return fell ? 'fell' : there ? '' : 'blocked'
}

async function walk (bot, { x, y, z }, signal) {
  const to = [x, y, z]; const view = new View(bot); const begin = point(bot.entity.position)
  if (far(begin, [x + 0.5, y, z + 0.5]) > FAR) return ['refused', 'too_far', {}]
  if (!view.block(...to)) return ['refused', 'not_loaded', {}]
  if (!view.sees(to) && !view.sees([x, y + 1, z])) return ['refused', 'not_in_sight', {}]
  if (view.floor(...to) === null) return ['refused', 'no_floor', {}]
  const way = view.way(feet(bot), to)
  if (!way) return ['refused', 'no_way', {}]
  let stop = ''
  try {
    // First the middle of her own cell, when it has a floor there: from the side, she can touch the next corner.
    const first = view.floor(...way[0].cell) === null ? 1 : 0
    for (let i = first; i < way.length && !stop; i++) stop = await step(bot, way[Math.max(0, i - 1)], way[i], signal)
  } finally { bot.clearControlStates() }
  await until(() => bot.entity.onGround && speed(bot) < 0.01, 1500, signal)
  await sleep(100, undefined, { signal }) // the last move goes out with the next tick
  if (!await confirmed(bot, signal)) return ['unknown', 'no_confirmation', {}]
  const data = state(bot)
  if (same(data.cell, to)) return ['ok', '', data]
  return [far(begin, point(bot.entity.position)) > 0.3 ? 'partial' : 'refused', stop || 'not_there', data]
}

async function dig (bot, { x, y, z, block: name }, signal, left) {
  const cell = [x, y, z]; const view = new View(bot); const block = view.block(...cell); const [fx, fy, fz] = feet(bot)
  if (!block) return ['refused', 'not_loaded', {}]
  if (block.name !== name) return ['refused', 'other_block', { now: block.name }]
  if (SUBSTITUTES.has(name)) return ['refused', 'ambiguous', {}]
  if (!block.diggable || WET.has(name)) return ['refused', 'cannot_dig', {}]
  if (far(view.eye, view.eye.map((n, i) => Math.min(Math.max(n, cell[i]), cell[i] + 1))) > REACH) return ['refused', 'too_far', {}]
  if (!view.sees(cell)) return ['refused', 'not_in_sight', {}]
  if (x === fx && z === fz && block.shapes.length && (y === fy || y === fy - 1)) return ['refused', 'under_her', {}]
  const time = bot.digTime(block); const wait = Math.max(CONFIRM_MS, time / 2)
  if (!Number.isFinite(time)) return ['refused', 'cannot_dig', {}]
  if (time + wait > left()) return ['refused', 'too_slow', {}]

  // The library sets the cell to air by itself when its time is over. Only these packets are from the server.
  let sent = null; let handled = false
  const read = () => { sent = bot.blockAt(block.position, false)?.name ?? null }
  const one = ({ location: at }) => { if (same(point(at), cell)) read() }
  const many = ({ chunkCoordinates: at, records }) => {
    const low = (x & 15) << 8 | (z & 15) << 4 | (y & 15)
    if (same(point(at), cell.map(n => n >> 4)) && records.some(record => (record & 0xfff) === low)) read()
  }
  const ack = () => { handled = true }
  const client = bot._client
  client.on('block_change', one); client.on('multi_block_change', many); client.on('acknowledge_player_digging', ack)
  try {
    const ended = () => { handled = false; if (sent === name) sent = null } // what the server sent before belongs to the start
    await settled(bot.dig(block, true).then(ended, ended), signal)
    if (await until(() => sent !== null && sent !== name, wait, signal)) return ['ok', '', { cell, was: name, now: sent }]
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
