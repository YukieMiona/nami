// A bot of the library with no server behind it: blocks in a Map, a player that walks, and a `server` that tells how
// the other side acts. The library sets a dug cell to air by itself, and so does this bot.
import { EventEmitter } from 'node:events'

export class Vec {
  constructor (x, y, z) { Object.assign(this, { x, y, z }) }
}

const FULL = [[0, 0, 0, 1, 1, 1]]
const SHAPES = { air: [], water: [], fire: [], powder_snow: [], short_grass: [], oak_slab: [[0, 0, 0, 1, 0.5, 1]], oak_fence: [[0.375, 0, 0.375, 0.625, 1.5, 0.625]] }
const PRIVATE = 'words of a player'

export class FakeBot extends EventEmitter {
  /** `cells` maps "x,y,z" to a name. Below y=64 all is stone, and above it air. */
  constructor (cells = {}, server = {}) {
    super()
    this.cells = new Map(Object.entries(cells)); this.server = server; this.did = []
    this.controls = {}; this.time = { timeOfDay: 6000 }; this.food = 20; this.heldItem = null; this.ended = false
    this.inventory = { items: () => [{ name: 'dirt', count: 3, customName: PRIVATE }, { name: 'dirt', count: 2 }] }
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
    this.entity = { position: new Vec(0.5, 64, 0.5), velocity: new Vec(0, 0, 0), eyeHeight: 1.62, onGround: true }
    this.health = dead ? 0 : 20
    if (dead) this.emit('death')
    this.timer = setInterval(() => this.tick(), 10)
  }

  respawn () { this.did.push('respawn'); this.health = 20 }
  waitForChunksToLoad () { return this.server.noChunks ? Promise.reject(new Error(PRIVATE)) : Promise.resolve() }
  end () { if (!this.ended) { this.ended = true; clearInterval(this.timer); this.did.push('end'); this.emit('end') } }

  name (x, y, z) { return this.cells.get(`${x},${y},${z}`) ?? (y < 64 ? 'stone' : 'air') }
  blockAt ({ x, y, z }) {
    if (Math.abs(x) > 40 || Math.abs(z) > 40) return null
    const name = this.name(x, y, z)
    return { name, shapes: SHAPES[name] ?? FULL, position: new Vec(x, y, z), diggable: !['air', 'bedrock'].includes(name), stateId: name, signText: PRIVATE }
  }

  _updateBlockState (p, name) { this.cells.set(`${p.x},${p.y},${p.z}`, name) }

  look (yaw) { this.yaw = yaw; return Promise.resolve() }
  setControlState (name, on) { if (on) this.did.push(name); this.controls[name] = on }
  clearControlStates () { this.controls = {}; this.did.push('clear') }

  /** The top of the ground under a place, for feet that can step up to `reach`. Null inside a wall. */
  ground (x, z, reach) {
    for (let y = Math.floor(reach) + 1; y > 0; y--) {
      const top = Math.max(0, ...this.blockAt(new Vec(Math.floor(x), y, Math.floor(z))).shapes.map(s => s[4]))
      if (top) return y + top <= reach ? y + top : null
    }
  }

  tick () {
    const p = this.entity.position; const v = this.entity.velocity; Object.assign(v, { x: 0, z: 0 })
    if (this.controls.forward && !this.server.stuck) Object.assign(v, { x: -Math.sin(this.yaw) * 0.08, z: -Math.cos(this.yaw) * 0.08 })
    const top = this.ground(p.x + v.x, p.z + v.z, p.y + (this.controls.jump ? 1.1 : 0.55))
    if (top === null) return Object.assign(v, { x: 0, z: 0 })
    p.x += v.x; p.z += v.z; p.y = Math.max(top, p.y - 0.4); this.entity.onGround = p.y === top
  }

  digTime () { return this.server.digTime ?? 30 }
  stopDigging () { this.did.push('stop_dig'); this.cancel?.(new Error(PRIVATE)) }

  async dig (block) {
    this.did.push('dig')
    const at = block.position; const before = block.name; const { dig = 'break' } = this.server
    const tell = name => { this._updateBlockState(at, name); this._client.emit('block_change', { location: at, type: name }) }
    setTimeout(() => tell(before), 5) // some servers send the block again at the start
    await new Promise((resolve, reject) => { this.cancel = reject; setTimeout(resolve, this.digTime()) })
    this._updateBlockState(at, 'air')
    setTimeout(() => {
      if (dig === 'break') tell('air')
      if (dig === 'many') {
        const low = (at.x & 15) << 8 | (at.z & 15) << 4 | (at.y & 15)
        this._client.emit('multi_block_change', { chunkCoordinates: new Vec(at.x >> 4, at.y >> 4, at.z >> 4), records: [7 << 12 | low] })
      }
      if (dig === 'refuse') tell(before)
      if (dig !== 'silent') this._client.emit('acknowledge_player_digging', { sequenceId: 2 })
    }, 10)
  }
}

export { PRIVATE }
