// A bot of the library with no server behind it: the real blocks and the real physics of the library, 20 ticks each
// second, in a world that is a Map. `server` tells how the other side acts. The library sets a dug cell to air by
// itself, and so does this bot.
import { EventEmitter } from 'node:events'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
export const { Vec3 } = require('vec3')
export const registry = require('prismarine-registry')('26.1')
const Block = require('prismarine-block')(registry)
const { Physics, PlayerState } = require('prismarine-physics')
const Item = require('prismarine-item')(registry)
const { createWindow } = require('prismarine-windows')(registry)
const REACTS = new Set(['barrel', 'crafting_table', 'furnace', 'note_block']) // a click uses them
export const PRIVATE = 'words of a player'
const point = p => [p.x, p.y, p.z].map(n => Math.round(n * 100) / 100 + 0).join()

export class FakeBot extends EventEmitter {
  /** `cells` maps "x,y,z" to a name. Below y=64 all is stone, and above it air. She enters at `at`. */
  constructor (cells = {}, server = {}, at = [0.5, 64, 0.5]) {
    super()
    Object.assign(this, { cells: new Map(Object.entries(cells)), server, start: at, did: [], touched: new Set(), low: at[1], ended: false })
    Object.assign(this, { registry, version: '26.1', food: 20, time: { timeOfDay: 6000 }, quickBarSlot: 0, sequence: 10, currentWindow: server.window ?? null, coming: new Map(), jumpTicks: 0, jumpQueued: false, fireworkRocketDuration: 0 })
    this.inventory = createWindow(0, 'minecraft:inventory', 'Inventory')
    for (const [slot, thing] of Object.entries(server.bag ?? { 9: ['dirt', 3], 10: ['dirt', 2] })) this.put(Number(slot), ...thing)
    this.world = { getBlock: p => this.blockAt(p) }; this.physics = Physics(registry, this.world); this.clearControlStates()
    this._client = new EventEmitter()
    this._client.write = (name, data) => {
      this.did.push(`${name} ${data.actionId}`)
      if (server.correct) Object.assign(this.entity.position, server.correct)
      if (!server.silent) setTimeout(() => this._client.emit('statistics', {}), server.slow ?? 5)
    }
    setTimeout(() => this.enter(), 5)
  }

  enter () {
    const { kick, refuse, hang, dead } = this.server
    if (hang) return
    if (refuse) { this.emit('error', Object.assign(new Error(PRIVATE), { code: 'ECONNREFUSED' })); return this.end() }
    if (kick) { this.emit('kicked', kick); return this.end() }
    this.entity = { id: 1, name: 'player', width: 0.6, position: new Vec3(...this.start), velocity: new Vec3(0, 0, 0), eyeHeight: 1.62, height: 1.8, yaw: 0, pitch: 0, onGround: true, effects: {}, attributes: {} }
    this.entities = { 1: this.entity }
    for (const drop of this.server.drops ?? []) this.drop(...drop)
    for (const [name, width, height, at] of this.server.mobs ?? []) this.entities[name] = { name, width, height, position: new Vec3(...at), metadata: [] }
    this.health = dead ? 0 : 20
    if (dead) this.emit('death')
    this.timer = setInterval(() => this.tick(), 50)
  }

  respawn () { this.did.push('respawn'); this.health = 20 }
  waitForChunksToLoad () { return this.server.noChunks ? Promise.reject(new Error(PRIVATE)) : Promise.resolve() }
  end () { if (!this.ended) { this.ended = true; clearInterval(this.timer); this.did.push('end'); this.emit('end') } }

  get heldItem () { return this.inventory.slots[36 + this.quickBarSlot] }
  put (slot, name, count) {
    this.inventory.updateSlot(slot, count ? Object.assign(new Item(registry.itemsByName[name].id, count), { customName: PRIVATE }) : null)
  }

  /** A thing on the ground at `at`. She can take it after `wait` ms. */
  drop (name, count, at, wait = 0) {
    const id = Object.keys(this.entities).length + 1; const orb = name === 'experience_orb'; const metadata = []
    if (!orb) metadata[8] = {}
    const getDroppedItem = () => orb ? null : { ...registry.itemsByName[name], type: registry.itemsByName[name].id, name, count, customName: PRIVATE }
    const ready = performance.now() + wait
    this.entities[id] = { id, name: orb ? name : 'item', width: 0.25, height: 0.25, position: new Vec3(...at), metadata, getDroppedItem, ready }
  }

  /** The server gives her what lies 1 block from her box. The bag comes later. */
  pickUp () {
    const { x, y, z } = this.entity.position
    for (const { id, position: p, ready, getDroppedItem } of Object.values(this.entities)) {
      const near = Math.abs(p.x - x) < 1.425 && Math.abs(p.z - z) < 1.425 && p.y + 0.25 > y - 0.5 && p.y < y + 2.3
      if (!ready || performance.now() < ready || !near) continue
      const item = getDroppedItem()
      const slots = this.inventory.slots.map((slot, i) => this.coming.get(i) ?? slot)
      const start = item && slots.findIndex((s, i) => i > 8 && s?.name === item.name && s.count < s.stackSize) // also slot 45, the other hand
      const slot = start === -1 ? slots.findIndex((s, i) => i > 8 && i < 45 && !s) : start
      if (slot === -1) continue
      const had = slots[slot]?.count ?? 0; const part = item ? Math.min(item.count, item.stackSize - had) : 0
      // The rest of a stack stays, and the server tells nothing about it (Paper 26.4.1).
      if (item && part < item.count) this.entities[id].ready = Infinity
      else { this._client.emit('collect', { collectedEntityId: id, collectorEntityId: 1, pickupItemCount: item?.count ?? 1 }); delete this.entities[id] }
      if (!item || this.server.noBag) continue
      item.count = had + part; this.coming.set(slot, item)
      setTimeout(() => { this.coming.delete(slot); this.put(slot, item.name, item.count) }, 200)
    }
  }

  name (x, y, z) { return this.cells.get(`${x},${y},${z}`) ?? (y < 64 ? 'stone' : 'air') }
  blockAt (p) {
    const { x, y, z } = p.floored()
    if (Math.abs(x) > 40 || Math.abs(z) > 40) return null
    const [name, properties = {}] = [this.name(x, y, z)].flat()
    const block = Block.fromStateId(registry.blocksByName[name].defaultState, 0)
    if ('waterlogged' in properties) block.isWaterlogged = true
    return Object.assign(block, { position: new Vec3(x, y, z), signText: PRIVATE })
  }

  _updateBlockState (p, state) { this.cells.set(`${p.x},${p.y},${p.z}`, typeof state === 'string' ? state : registry.blocksByStateId[state].name) }

  look (yaw) { this.entity.yaw = yaw; return Promise.resolve() }
  setControlState (name, on) { if (on) this.did.push(name); if (name === 'jump' && on) this.jumpQueued = true; this.controls[name] = on }
  clearControlStates () { this.controls = { forward: false, back: false, left: false, right: false, jump: false, sprint: false, sneak: false }; this.did.push('clear') }

  tick () {
    if (!this.server.stuck) this.physics.simulatePlayer(new PlayerState(this, this.controls), this.world).apply(this)
    this.emit('physicsTick'); this.pickUp()
    const { x, y, z } = this.entity.position; this.low = Math.min(this.low, y)
    for (const i of [x - 0.299, x + 0.299]) for (const j of [y - 0.01, y + 0.01, y + 1, y + 1.79]) for (const k of [z - 0.299, z + 0.299]) this.touched.add(this.blockAt(new Vec3(i, j, k))?.name)
  }

  digTime () { return this.server.digTime ?? 30 }
  stopDigging () { this.did.push('stop_dig'); this.cancel?.(new Error(PRIVATE)) }

  /** The server has this block in the cell now, and tells it. */
  tell (at, name) { this._updateBlockState(at, name); this._client.emit('block_change', { location: at }) }

  setQuickBarSlot (slot) { this.did.push(`hand ${slot}`); if (!this.server.keepsHand) this.quickBarSlot = slot }
  async clickWindow (slot, mouseButton, mode) {
    this.did.push(`swap ${slot} ${mouseButton}`)
    this.inventory.acceptClick({ slot, mouseButton, mode, item: this.inventory.slots[slot] })
  }

  _nextSequence () { return ++this.sequence }

  async _genericPlace (base, face, { delta }) {
    const sequenceId = this._nextSequence(); const at = base.position.plus(face); const { name, count } = this.heldItem
    const slot = 36 + this.quickBarSlot; const { place = 'put' } = this.server; const ack = id => this._client.emit('acknowledge_player_digging', { sequenceId: id })
    this.did.push(`click ${point(base.position)} ${point(face)} ${point(delta)}`)
    ack(sequenceId - 2) // the late answer to an earlier dig
    const opens = REACTS.has(base.name) && !this.controls.sneak
    if (opens) this.did.push('open')
    setTimeout(() => {
      if (opens || place === 'silent') return
      if (place === 'put' || place === 'theirs') this.tell(at, name)
      if (place === 'theirs') this.put(20) // the server sends another slot
      if (place === 'other') this.tell(at, 'cobblestone')
      if (place === 'spent') this.put(slot, name, count - 1)
      ack(sequenceId)
      if (place === 'put' || place === 'elsewhere') setTimeout(() => this.put(slot, name, count - 1), 30)
    }, 10)
  }

  async dig (block) {
    this.did.push('dig')
    const at = block.position; const before = block.name; const { dig = 'break', meanwhile } = this.server
    setTimeout(() => this.tell(at, meanwhile ?? before), 5) // some servers send the block again at the start
    await new Promise((resolve, reject) => { this.cancel = reject; setTimeout(resolve, this.digTime()) })
    this._updateBlockState(at, 'air')
    setTimeout(() => {
      if (dig === 'break') this.tell(at, 'air')
      if (dig === 'many') {
        const low = (at.x & 15) << 8 | (at.z & 15) << 4 | (at.y & 15)
        this._client.emit('multi_block_change', { chunkCoordinates: new Vec3(at.x >> 4, at.y >> 4, at.z >> 4), records: [7 << 12 | low] })
      }
      if (dig === 'refuse') this.tell(at, before)
      if (dig === 'other') this.tell(at, 'cobblestone')
      if (dig !== 'silent') this._client.emit('acknowledge_player_digging', { sequenceId: 2 })
    }, 10)
  }
}
