// The body with a fake bot (fake.mjs): `npm test` in the folder above. No package and no server is necessary.
import assert from 'node:assert/strict'
import { readFileSync, writeFileSync } from 'node:fs'
import { PassThrough } from 'node:stream'
import { test } from 'node:test'
import { setTimeout as sleep } from 'node:timers/promises'
import { Session } from '../session.mjs'
import { FakeBot, PRIVATE } from './fake.mjs'

const RECORD = new URL('transcript.jsonl', import.meta.url)
const WHO = { v: 1, generation: 'g1', session: 's1', visit: 'v1' }

/** One visit. `ask` gives the answer, or null when the body ended with no answer. */
class Visit {
  constructor (cells, server) {
    this.input = new PassThrough(); this.output = new PassThrough(); this.lines = []; this.seq = 0; this.code = null; this.log = []
    this.output.on('data', data => this.lines.push(...data.toString().trim().split('\n')))
    const connect = () => { this.bot = new FakeBot(cells, server); return this.bot }
    this.session = new Session({ input: this.input, output: this.output, connect, exit: code => { this.code = code } })
    this.session.start()
  }

  send (op, more = {}) { this.input.write(JSON.stringify({ ...WHO, op, seq: this.seq++, deadline_ms: 20000, ...more }) + '\n') }

  async ask (op, more) {
    const had = this.lines.length; const begin = performance.now()
    this.send(op, more)
    while (this.lines.length === had) { if (this.code !== null) return null; assert.ok(performance.now() - begin < 9000, 'no answer'); await sleep(5) }
    assert.equal(this.lines.length, had + 1)
    assert.ok(!this.lines[had].includes(PRIVATE) && this.lines[had].length < 16384)
    return JSON.parse(this.lines[had])
  }

  async act (name, args = {}, more = {}) { return await this.ask('act', { action: { name, args }, ...more }) }
  async over (ms = 1000) { for (let i = 0; i < ms && this.code === null; i += 5) await sleep(5); return this.code === 0 && this.bot?.ended !== false }
}

const said = answer => answer && [answer.status, answer.reason]

/** An open visit, one action, and the end. */
async function once (cells, server, name, args, more) {
  const visit = new Visit(cells, server)
  assert.deepEqual(said(await visit.ask('open')), ['ok', ''])
  const answer = await visit.act(name, args, more)
  visit.input.end(); assert.ok(await visit.over())
  return { answer, said: said(answer), did: visit.bot.did, bot: visit.bot }
}

test('the transcript is what the body says', async () => {
  const visit = new Visit({ '2,64,0': 'dirt', '0,64,3': 'snow_block' })
  const steps = [['open'], ['act', 'look', {}], ['act', 'dig', { x: 2, y: 64, z: 0, block: 'dirt' }],
    ['act', 'dig', { x: 0, y: 64, z: 3, block: 'snow_block' }], ['act', 'walk', { x: 2, y: 64, z: 0 }], ['act', 'fly', {}], ['close']]
  const rows = []
  for (const [op, name, args] of steps) {
    const answer = name ? await visit.act(name, args) : await visit.ask(op)
    if (answer.data.at) answer.data.at = answer.data.at.map(Math.floor) // the last centimeters depend on the clock
    rows.push(JSON.stringify({ op, ...(name && { action: { name, args } }), answer }))
  }
  assert.ok(await visit.over())
  if (process.env.WRITE_TRANSCRIPT) writeFileSync(RECORD, rows.join('\n') + '\n')
  assert.deepEqual(rows, readFileSync(RECORD, 'utf8').trim().split('\n'))
})

test('open gives a reason for each server that does not let her in', async () => {
  const cases = [[{ refuse: true }, 'no_server'], [{ hang: true }, 'no_answer'], [{ noChunks: true }, 'no_chunks'],
    [{ kick: { value: 'The server is full! ' + PRIVATE } }, 'full'], [{ kick: '{"translate":"multiplayer.disconnect.not_whitelisted"}' }, 'not_allowed'],
    [{ kick: 'Outdated client' }, 'version'], [{ kick: 'Connection throttled!' }, 'too_soon'], [{ kick: PRIVATE }, 'kicked']]
  for (const [server, reason] of cases) {
    const visit = new Visit({}, server); const begin = performance.now()
    assert.deepEqual(said(await visit.ask('open', { deadline_ms: 400 })), ['refused', reason])
    assert.ok(performance.now() - begin < 390); assert.ok(await visit.over(), reason)
  }
})

test('a player that died before comes back, and a death in the visit ends it', async () => {
  const visit = new Visit({}, { dead: true })
  assert.deepEqual(said(await visit.ask('open')), ['ok', '']); assert.ok(visit.bot.did.includes('respawn'))
  visit.bot.emit('death'); assert.ok(await visit.over())
})

test('look tells only what a line from her eyes reaches', async () => {
  const wall = {}; for (let x = -2; x <= 2; x++) for (let y = 64; y <= 67; y++) wall[`${x},${y},-3`] = 'glass'
  const { answer } = await once({ ...wall, '0,65,-5': 'diamond_ore', '3,64,0': 'birch_log', '0,64,3': 'oak_sign' }, {}, 'look', {})
  const names = Object.fromEntries(answer.data.blocks.map(b => [b.name, b]))
  assert.equal(names.diamond_ore, undefined); assert.equal(names.birch_log.sure, false); assert.equal(names.oak_sign.sure, true)
  assert.deepEqual(names.birch_log.at, [3, 64, 0]); assert.deepEqual(answer.data.bag, { dirt: 5 })
})

/** A hole of this depth in front of her. */
function hole (depth) {
  const cells = {}; for (let x = 4; x <= 14; x++) for (let z = -1; z <= 1; z++) for (let y = 64 - depth; y < 64; y++) cells[`${x},${y},${z}`] = 'air'
  return cells
}

test('walk goes there: around a wall, up a block, over a slab, down 3', async () => {
  for (const [cells, to] of [[{ '2,64,0': 'oak_fence' }, [4, 64, 0]], [{ '2,64,0': 'stone' }, [2, 65, 0]],
    [{ '1,64,0': 'oak_slab' }, [1, 64, 0]], [hole(3), [11, 61, 0]]]) {
    const got = await once(cells, {}, 'walk', { x: to[0], y: to[1], z: to[2] })
    assert.deepEqual(got.said, ['ok', ''], JSON.stringify(to)); assert.deepEqual(got.answer.data.cell, to)
    assert.ok(got.did.includes('client_command request_stats') && !got.did.includes('dig'))
  }
})

test('walk refuses before the first step', async () => {
  const ring = name => { const c = {}; for (let x = -1; x <= 1; x++) for (let z = -1; z <= 1; z++) if (x || z) for (let y = name === 'fire' ? 64 : 60; y <= 64; y++) c[`${x},${y},${z}`] = name; return c }
  const wall = {}; for (let y = 64; y <= 68; y++) for (let x = -9; x <= 9; x++) wall[`${x},${y},3`] = 'stone'
  for (const [cells, to, reason] of [[{}, [33, 64, 0], 'too_far'], [wall, [0, 64, 5], 'not_in_sight'], [{}, [3, 66, 0], 'no_floor'],
    [{ '3,63,0': 'magma_block' }, [3, 64, 0], 'no_floor'], [ring('fire'), [3, 64, 0], 'no_way'], [ring('air'), [3, 64, 0], 'no_way'],
    [ring('powder_snow'), [3, 64, 0], 'no_way'], [hole(4), [13, 60, 0], 'no_way']]) {
    const got = await once(cells, {}, 'walk', { x: to[0], y: to[1], z: to[2] })
    assert.deepEqual(got.said, ['refused', reason]); assert.ok(!got.did.includes('forward'), reason)
  }
})

test('the place of a walk is the one of the server', async () => {
  const put = await once({}, { correct: { x: 1.5 } }, 'walk', { x: 4, y: 64, z: 0 })
  assert.deepEqual([...put.said, put.answer.data.cell[0]], ['partial', 'not_there', 1])
  assert.deepEqual((await once({}, { silent: true }, 'walk', { x: 2, y: 64, z: 0 })).said, ['unknown', 'no_confirmation'])
  assert.deepEqual((await once({}, { stuck: true }, 'walk', { x: 2, y: 64, z: 0 })).said, ['refused', 'blocked'])
})

test('a way that changes stops her', async () => {
  const visit = new Visit({}); await visit.ask('open')
  setTimeout(() => { for (let z = -9; z <= 9; z++) visit.bot.cells.set(`5,63,${z}`, 'air') }, 100)
  const answer = await visit.act('walk', { x: 8, y: 64, z: 0 })
  assert.deepEqual(said(answer), ['partial', 'way_changed']); assert.equal(answer.data.cell[0], 4)
  visit.input.end(); assert.ok(await visit.over())
})

test('a dig is ok only when the server changed the cell', async () => {
  const args = { x: 2, y: 64, z: 0, block: 'dirt' }; const cells = { '2,64,0': 'dirt' }
  for (const [dig, want] of [['break', ['ok', '']], ['many', ['ok', '']], ['refuse', ['refused', 'not_broken']],
    ['ack', ['refused', 'not_broken']], ['silent', ['unknown', 'no_confirmation']]]) {
    const got = await once(cells, { dig }, 'dig', args)
    assert.deepEqual(got.said, want, dig)
    if (want[0] === 'refused') assert.equal(got.bot.name(2, 64, 0), 'dirt') // the guess of the library is gone
  }
})

test('dig refuses before the first hit', async () => {
  const cells = { '2,64,0': 'snow_block', '3,64,3': 'bedrock', '2,63,0': 'dirt', '-2,64,0': 'dirt', '9,64,0': 'dirt', '0,64,-2': 'water' }
  for (const [x, y, z, block, reason, server] of [[2, 64, 0, 'snow_block', 'ambiguous'], [-2, 64, 0, 'stone', 'other_block'], [3, 64, 3, 'bedrock', 'cannot_dig'],
    [0, 64, -2, 'water', 'cannot_dig'], [2, 63, 0, 'dirt', 'not_in_sight'], [9, 64, 0, 'dirt', 'too_far'], [0, 63, 0, 'stone', 'under_her'],
    [99, 64, 0, 'dirt', 'not_loaded'], [-2, 64, 0, 'dirt', 'too_slow', { digTime: 17000 }], [-2, 64, 0, 'dirt', 'cannot_dig', { digTime: Infinity }]]) {
    const got = await once(cells, server, 'dig', { x, y, z, block })
    assert.deepEqual(got.said, ['refused', reason]); assert.ok(!got.did.includes('dig'), reason)
  }
})

test('arguments that do not fit do nothing', async () => {
  for (const [name, args] of [['walk', { x: 1, y: 64 }], ['walk', { x: 1.5, y: 64, z: 0 }], ['walk', { x: '1', y: 64, z: 0 }], ['look', { far: true }],
    ['dig', { x: 1, y: 64, z: 0, block: 7 }], ['walk', { x: 1, y: 64, z: 0, dig: true }]]) {
    assert.deepEqual((await once({}, {}, name, args)).said, ['refused', 'bad_args'])
  }
  assert.deepEqual((await once({}, {}, 'constructor', {})).said, ['refused', 'unknown_action'])
})

test('each end stops the action, leaves the server and gives no late answer', async () => {
  const ends = { eof: v => v.input.end(), signal: v => v.session.leave(), second: v => v.send('close'), garbage: v => v.input.write('{}\n') }
  const kicks = { kicked: v => v.bot.emit('kicked', PRIVATE), connection: v => v.bot.end(), dead: v => v.bot.emit('death') }
  for (const [name, args] of [['walk', { x: 9, y: 64, z: 0 }], ['dig', { x: 2, y: 64, z: 0, block: 'dirt' }]]) {
    for (const [what, end] of Object.entries({ ...ends, ...kicks, deadline: null })) {
      const visit = new Visit(name === 'dig' ? { '2,64,0': 'dirt' } : {}, { digTime: 600 }); await visit.ask('open')
      // A dig that does not fit in its time is refused, so the clock of the test moves the end of a dig.
      const more = end ? {} : { deadline_ms: name === 'walk' ? 300 : 4900 }
      if (!end && name === 'dig') visit.bot.server.dig = 'silent'
      const answer = visit.act(name, args, more)
      await sleep(100)
      if (!end && name === 'dig') visit.session.over.abort('deadline')
      end?.(visit)
      assert.deepEqual(said(await answer), what in ends ? null : ['unknown', what], `${name} ${what}`)
      assert.ok(await visit.over(), `${name} ${what}`)
      const { did } = visit.bot; const last = Math.max(did.lastIndexOf('forward'), did.lastIndexOf('dig'))
      assert.ok(last >= 0 && did.lastIndexOf('clear') > last && did.lastIndexOf('stop_dig') > last, `${name} ${what}`)
      const count = did.length; await sleep(60); assert.equal(did.length, count, `${name} ${what} goes on`)
    }
  }
})

test('a frame of another visit, or out of its turn, ends the visit with no action', async () => {
  for (const more of [{ visit: 'v2' }, { session: 's2' }, { generation: 'g2' }, { seq: 5 }, { v: 2 }, { deadline_ms: 0 }, { extra: 1 }, { action: { name: 'look', args: [] } }]) {
    const visit = new Visit({}); await visit.ask('open')
    assert.equal(await visit.act('look', {}, more), null); assert.ok(await visit.over())
  }
  const early = new Visit({}); assert.equal(await early.act('look'), null); assert.equal(early.bot, undefined)
})
