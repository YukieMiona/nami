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
const RECIPES = Object.values(registry.recipes).flat()
const REACTS = new Set(['barrel', 'crafting_table', 'furnace', 'note_block']) // a click uses them
export const PRIVATE = 'words of a player'
const point = p => [p.x, p.y, p.z].map(n => Math.round(n * 100) / 100 + 0).join()

export class FakeBot extends EventEmitter {
  /** `cells` maps "x,y,z" to a name. Below y=64 all is stone, and above it air. She enters at `at`. */
  constructor (cells = {}, server = {}, at = [0.5, 64, 0.5]) {
    super()
    Object.assign(this, { cells: new Map(Object.entries(cells)), server, start: at, did: [], touched: new Set(), low: at[1], ended: false })
    Object.assign(this, { registry, version: '26.1', food: 20, time: { timeOfDay: 6000 }, quickBarSlot: 0, sequence: 10, currentWindow: server.window ?? null, coming: new Map(), open: null, sneaks: 0, clicks: 0, fallen: [], jumpTicks: 0, jumpQueued: false, fireworkRocketDuration: 0 })
    this.inventory = createWindow(0, 'minecraft:inventory', 'Inventory')
    for (const [slot, thing] of Object.entries(server.bag ?? { 9: ['dirt', 3], 10: ['dirt', 2] })) this.put(Number(slot), ...thing)
    this.world = { getBlock: p => this.blockAt(p) }; this.physics = Physics(registry, this.world); this.clearControlStates()
    this._client = new EventEmitter()
    this._client.write = (name, data) => {
      if (name === 'window_click') return this.later(() => this.clicked(data), `slot ${data.slot},${data.mouseButton},${data.mode}`)
      if (name === 'close_window') return this.later(() => this.closed(), `close ${data.windowId}`)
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
  end () { if (!this.ended) { this.ended = true; this.spill(); clearInterval(this.timer); this.did.push('end'); this.emit('end') } }

  get heldItem () { return this.inventory.slots[36 + this.quickBarSlot] }
  put (slot, name, count, window = this.inventory) {
    window.updateSlot(slot, count ? Object.assign(new Item(registry.itemsByName[name].id, count), { customName: PRIVATE }) : null)
  }

  later (act, what) { this.did.push(what); setTimeout(() => { if (!this.ended) act() }, this.server.slow ?? 5) }

  /** What the server has in the crafting field and on the cursor. It is on the ground when she leaves with no close. */
  field () { const window = this.open ?? this.inventory; return window.slots.slice(1, window === this.inventory ? 5 : window.type === 'minecraft:crafting' ? 10 : 1) }
  spill () { for (const item of [...this.field(), (this.open ?? this.inventory).selectedItem]) if (item) this.fallen.push(item.name) }

  /** The server puts this in her bag. What does not fit falls on the ground. */
  store (window, name, count, back = false) {
    const { stackSize } = registry.itemsByName[name]; const other = this.inventory.slots[45]
    if (back && other?.name === name) { const part = Math.min(count, stackSize - other.count); this.put(45, name, other.count + part); count -= part }
    for (const same of [true, false]) {
      for (let i = window.inventoryEnd - 1; i >= window.inventoryStart; i--) {
        const slot = window.slots[i]; const part = Math.min(count, stackSize - (slot?.count ?? 0))
        if (part > 0 && (same ? slot?.name === name && !slot.components?.length : !slot)) { this.put(i, name, (slot?.count ?? 0) + part, window); count -= part }
      }
    }
    if (count) this.fallen.push(name)
  }

  /** What the server offers for the field: `offers` of the test, or the recipe of the library in any place of the field. */
  offer (window) {
    if ('offers' in this.server) return this.server.offers
    const ids = this.field().map(item => item?.type ?? null); const wide = Math.sqrt(ids.length)
    let rows = Array.from({ length: wide }, (_, y) => ids.slice(y * wide, (y + 1) * wide)); const has = list => list.some(id => id !== null)
    const columns = Array.from({ length: wide }, (_, x) => x).filter(x => has(rows.map(row => row[x])))
    rows = rows.filter(has).map(row => row.slice(columns[0], columns.at(-1) + 1)); const loose = ids.filter(id => id !== null).sort()
    const found = RECIPES.find(({ inShape, ingredients }) => String(inShape ?? [...ingredients].sort()) === String(inShape ? rows : loose) && (!inShape || inShape.length === rows.length))
    return found && loose.length ? [registry.items[found.result.id].name, found.result.count] : null
  }

  /** A click as Paper 26.4.1 handles it: all slots and the cursor come after it, two times after a click on the result. */
  clicked ({ windowId, slot, mouseButton, mode }) {
    const window = this.open ?? this.inventory; const cell = slot > 0 && slot < window.inventoryStart; const item = window.slots[slot]
    if (windowId !== window.id || this.server.deaf) return
    if (slot >= 0) this.clicks++
    if (slot >= 0 && this.server.onClick?.(this, this.clicks) === false) return
    if (mode === 0) window.acceptClick({ slot, mouseButton, mode, item })
    if (mode === 1 && item) {
      if (cell) this.put(slot, null, 0, window)
      else for (const [i, part] of this.field().entries()) if (part) this.put(i + 1, part.name === 'milk_bucket' ? 'bucket' : part.name, part.name === 'milk_bucket' ? 1 : part.count - 1, window)
      this.store(window, item.name, item.count)
    }
    this.put(0, ...(this.offer(window) ?? [null, 0]), window)
    const send = () => this.emit(`setWindowItems:${windowId}`)
    send(); if (mode === 1 && !cell) setTimeout(send, (this.server.slow ?? 5) / 2)
  }

  /** The server puts the things of the field and the cursor in the bag. */
  closed () {
    if (this.foreign) { this.foreign = false; return } // the field of her bag stays full below another window
    if (this.late) { // the window that she asked for comes when she does not wait any more
      this.late = false; this.currentWindow = createWindow(8, 'minecraft:crafting', 'x'); this.emit('windowOpen', this.currentWindow)
    }
    const { open, inventory } = this; const back = [...this.field(), (open ?? inventory).selectedItem]
    const from = open?.inventoryStart - 9
    if (open) for (let i = 9; i < 45; i++) this.put(i, open.slots[i + from]?.name, open.slots[i + from]?.count)
    for (let i = 0; i < 5; i++) this.put(i)
    this.open = inventory.selectedItem = null
    for (const item of back) if (item) this.store(inventory, item.name, item.count, true)
  }

  closeWindow ({ id }) { this._client.write('close_window', { windowId: id }); this.currentWindow = null }
  lookAt () { return Promise.resolve() }

  /** A click on a block. `table` tells what opens. */
  async activateBlock (block, face, delta) {
    const { table = 'minecraft:crafting' } = this.server
    this.later(() => {
      this.late = this.server.late
      if (this.sneaks || !table) return
      const window = createWindow(7, table, 'x'); const from = window.inventoryStart - 9
      for (let i = 9; i < 45; i++) this.put(i + from, this.inventory.slots[i]?.name, this.inventory.slots[i]?.count, window)
      this.open = this.currentWindow = window; this.emit('windowOpen', window)
    }, `use ${point(block.position)} ${point(face)} ${point(delta)}`)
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
    const kind = registry.blocksByName[name]
    const block = properties.axis ? Block.fromProperties(kind.id, properties, 0) : Block.fromStateId(kind.defaultState, 0)
    if ('waterlogged' in properties) block.isWaterlogged = true
    return Object.assign(block, { position: new Vec3(x, y, z), signText: PRIVATE })
  }

  _updateBlockState (p, state) { this.cells.set(`${p.x},${p.y},${p.z}`, typeof state !== 'number' ? state : registry.blocksByStateId[state].name) }

  look (yaw) { this.entity.yaw = yaw; return Promise.resolve() }
  setControlState (name, on) { if (on) this.did.push(name); if (name === 'jump' && on) this.jumpQueued = true; if (name === 'sneak' && on) this.sneaks = 2; this.controls[name] = on }
  clearControlStates () { this.controls = { forward: false, back: false, left: false, right: false, jump: false, sprint: false, sneak: false }; this.did.push('clear') }

  tick () {
    if (!this.server.stuck) this.physics.simulatePlayer(new PlayerState(this, this.controls), this.world).apply(this)
    if (!this.controls.sneak && this.sneaks) this.sneaks-- // the server knows it later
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
    const slot = 36 + this.quickBarSlot; const place = this.server.at?.[point(at)] ?? this.server.place ?? 'put'; const ack = id => this._client.emit('acknowledge_player_digging', { sequenceId: id })
    this.did.push(`click ${point(base.position)} ${point(face)} ${point(delta)}`)
    ack(sequenceId - 2) // the late answer to an earlier dig
    const opens = REACTS.has(base.name) && !this.controls.sneak
    if (opens) this.did.push('open')
    setTimeout(() => {
      if (opens || place === 'silent') return
      const log = registry.blocksByName[name].states.some(state => state.name === 'axis')
      if (place === 'put' || place === 'theirs') this.tell(at, log ? [name, { axis: this.server.axis ?? (face.x ? 'x' : face.y ? 'y' : 'z') }] : name)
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
