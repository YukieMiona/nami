// A bot of the library with no server behind it: the real blocks and the real physics of the library, 20 ticks each
// second, in a world that is a Map. `server` tells how the other side acts. The library sets a dug cell to air by
// itself, and so does this bot.
import { EventEmitter } from 'node:events'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
export const { Vec3 } = require('vec3')
const registry = require('prismarine-registry')('26.1')
const Block = require('prismarine-block')(registry)
const { Physics, PlayerState } = require('prismarine-physics')
export const PRIVATE = 'words of a player'

export class FakeBot extends EventEmitter {
  /** `cells` maps "x,y,z" to a name. Below y=64 all is stone, and above it air. She enters at `at`. */
  constructor (cells = {}, server = {}, at = [0.5, 64, 0.5]) {
    super()
    Object.assign(this, { cells: new Map(Object.entries(cells)), server, start: at, did: [], touched: new Set(), low: at[1], ended: false })
    Object.assign(this, { registry, version: '26.1', food: 20, time: { timeOfDay: 6000 }, heldItem: null, jumpTicks: 0, jumpQueued: false, fireworkRocketDuration: 0 })
    this.inventory = { slots: [], items: () => [{ name: 'dirt', count: 3, customName: PRIVATE }, { name: 'dirt', count: 2 }] }
    this.world = { getBlock: p => this.blockAt(p) }; this.physics = Physics(registry, this.world); this.clearControlStates()
    this._client = new EventEmitter()
    this._client.write = (name, data) => {
      this.did.push(`${name} ${data.actionId}`)
      if (server.correct) Object.assign(this.entity.position, server.correct)
      if (!server.silent) setTimeout(() => this._client.emit('statistics', {}), 5)
    }
    setTimeout(() => this.enter(), 5)
  }

  enter () {
    const { kick, refuse, hang, dead } = this.server
    if (hang) return
    if (refuse) { this.emit('error', Object.assign(new Error(PRIVATE), { code: 'ECONNREFUSED' })); return this.end() }
    if (kick) { this.emit('kicked', kick); return this.end() }
    this.entity = { position: new Vec3(...this.start), velocity: new Vec3(0, 0, 0), eyeHeight: 1.62, height: 1.8, yaw: 0, pitch: 0, onGround: true, effects: {}, attributes: {} }
    this.health = dead ? 0 : 20
    if (dead) this.emit('death')
    this.timer = setInterval(() => this.tick(), 50)
  }

  respawn () { this.did.push('respawn'); this.health = 20 }
  waitForChunksToLoad () { return this.server.noChunks ? Promise.reject(new Error(PRIVATE)) : Promise.resolve() }
  end () { if (!this.ended) { this.ended = true; clearInterval(this.timer); this.did.push('end'); this.emit('end') } }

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
    this.emit('physicsTick')
    const { x, y, z } = this.entity.position; this.low = Math.min(this.low, y)
    for (const i of [x - 0.299, x + 0.299]) for (const j of [y - 0.01, y + 0.01, y + 1, y + 1.79]) for (const k of [z - 0.299, z + 0.299]) this.touched.add(this.blockAt(new Vec3(i, j, k))?.name)
  }

  digTime () { return this.server.digTime ?? 30 }
  stopDigging () { this.did.push('stop_dig'); this.cancel?.(new Error(PRIVATE)) }

  /** The server has this block in the cell now, and tells it. */
  tell (at, name) { this._updateBlockState(at, name); this._client.emit('block_change', { location: at }) }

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
