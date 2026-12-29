// The body with a fake bot (fake.mjs), which has the physics of the library: `npm ci` and `npm test` in the folder above.
import assert from 'node:assert/strict'
import { readFileSync, writeFileSync } from 'node:fs'
import { PassThrough } from 'node:stream'
import { test } from 'node:test'
import { setTimeout as sleep } from 'node:timers/promises'
import { Session } from '../session.mjs'
import { FakeBot, PRIVATE, registry } from './fake.mjs'

const RECORD = new URL('transcript.jsonl', import.meta.url)
const WHO = { v: 1, generation: 'g1', session: 's1', visit: 'v1' }

/** One visit. `ask` gives the answer, or null when the body ended with no answer. */
class Visit {
  constructor (cells, server, at) {
    this.input = new PassThrough(); this.output = new PassThrough(); this.lines = []; this.seq = 0; this.code = null; this.log = []
    this.output.on('data', data => this.lines.push(...data.toString().trim().split('\n')))
    const connect = () => { this.bot = Object.assign(new FakeBot(cells, server, at), { kept: new Set(server?.kept) }); return this.bot }
    this.session = new Session({ input: this.input, output: this.output, connect, exit: code => { this.code = code } })
    this.session.start()
  }

  send (op, more = {}) { this.input.write(JSON.stringify({ ...WHO, op, seq: this.seq++, deadline_ms: 30000, ...more }) + '\n') }

  async ask (op, more) {
    const had = this.lines.length; const begin = performance.now()
    this.send(op, more)
    while (this.lines.length === had) { if (this.code !== null) return null; assert.ok(performance.now() - begin < 20000, 'no answer'); await sleep(5) }
    assert.equal(this.lines.length, had + 1)
    assert.ok(!this.lines[had].includes(PRIVATE) && this.lines[had].length < 16384)
    return JSON.parse(this.lines[had])
  }

  async act (name, args = {}, more = {}) { return await this.ask('act', { action: { name, args }, ...more }) }
  async over (ms = 1000) { for (let i = 0; i < ms && this.code === null; i += 5) await sleep(5); return this.code === 0 && this.bot?.ended !== false }
}

const said = answer => answer && [answer.status, answer.reason]

/** An open visit, one action, and the end. `during` can change the world while she acts. */
async function once (cells, server, name, args, { at, during, ...more } = {}) {
  const visit = new Visit(cells, server, at)
  assert.deepEqual(said(await visit.ask('open')), ['ok', ''])
  const asked = visit.act(name, args, more); during?.(visit.bot); const answer = await asked; const { x = 0, z = 0 } = visit.bot.entity.velocity
  visit.input.end(); assert.ok(await visit.over())
  return { answer, said: said(answer), did: visit.bot.did, bot: visit.bot, still: Math.hypot(x, z) < 0.01 }
}

/** Cells with this name: each range is [first, last]. */
function fill (name, [x0, x1], [y0, y1], [z0, z1]) {
  const cells = {}; for (let x = x0; x <= x1; x++) for (let y = y0; y <= y1; y++) for (let z = z0; z <= z1; z++) cells[`${x},${y},${z}`] = name
  return cells
}
const go = (cells, [x, y, z], more, server = {}) => once(cells, server, 'walk', { x, y, z }, more)

test('the transcript is what the body says', async () => {
  const visit = new Visit({ '2,64,0': 'dirt', '0,64,3': 'snow_block' }, { drops: [['oak_log', 2, [-1.5, 64, 2.5]]] })
  const steps = [['open'], ['act', 'look', {}], ['act', 'dig', { x: 2, y: 64, z: 0, block: 'dirt' }],
    ['act', 'dig', { x: 0, y: 64, z: 3, block: 'snow_block' }], ['act', 'walk', { x: 2, y: 64, z: 0 }],
    ['act', 'place', { x: 2, y: 64, z: 2, block: 'dirt' }], ['act', 'collect', {}],
    ['act', 'recipe', { item: 'torch', count: 4 }], ['act', 'craft', { item: 'oak_planks', count: 4 }],
    ['act', 'dig', { x: 0, y: 64, z: 3, block: 'dirt' }], ['act', 'craft', { item: 'torch', count: 4 }],
    ['act', 'build', { x: 2, y: 64, z: 2, to_x: 0, to_y: 64, to_z: 2, block: 'dirt' }], ['act', 'fly', {}], ['close']]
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
  const late = new Visit({}, { hang: true }); late.session.begin -= 350; const begin = performance.now() // the time before the first frame counts
  assert.deepEqual(said(await late.ask('open', { deadline_ms: 400 })), ['refused', 'no_answer']); assert.ok(performance.now() - begin < 200)
})

test('a player that died before comes back, and a death in the visit ends it', async () => {
  const visit = new Visit({}, { dead: true })
  assert.deepEqual(said(await visit.ask('open')), ['ok', '']); assert.ok(visit.bot.did.includes('respawn'))
  visit.bot.emit('death'); assert.ok(await visit.over())
})

test('look tells only what a line from her eyes reaches', async () => {
  // Two walls that meet at a corner have no gap between them.
  const corner = { ...fill('stone', [-1, -1], [64, 66], [0, 0]), ...fill('stone', [0, 0], [64, 66], [1, 1]), '-1,65,1': 'gold_ore' }
  const { answer } = await once({ ...fill('glass', [-2, 2], [64, 67], [-3, -3]), ...corner, '0,65,-5': 'diamond_ore', '3,64,0': 'birch_log', '3,64,2': 'oak_sign' }, {}, 'look', {})
  const names = Object.fromEntries(answer.data.blocks.map(b => [b.name, b]))
  assert.equal(names.diamond_ore, undefined); assert.equal(names.gold_ore, undefined); assert.equal(names.birch_log.sure, false); assert.equal(names.oak_sign.sure, true)
  assert.deepEqual(names.birch_log.at, [3, 64, 0]); assert.deepEqual(answer.data.bag, { dirt: 5 })
})

test('walk goes there: around a post, up a block, over a slab, down 3, on narrow ways', async () => {
  const bridge = { ...fill('air', [-9, 14], [40, 63], [-9, 9]), ...fill('stone', [0, 3], [63, 63], [0, 0]), ...fill('stone', [3, 3], [63, 63], [0, 3]) }
  await Promise.all([[{ '2,64,0': 'oak_fence' }, [4, 64, 0]], [{ '2,64,0': 'stone' }, [2, 65, 0]], [{ '1,64,0': 'oak_slab' }, [1, 64, 0]], [{ '2,64,0': 'oak_slab' }, [3, 64, 0], [0.7, 64, 0.5]],
    [{ '2,64,0': 'white_carpet', '3,63,0': 'soul_sand', '4,63,0': 'farmland' }, [6, 64, 0]], [fill('air', [4, 14], [61, 63], [-1, 1]), [11, 61, 0]],
    [bridge, [3, 64, 3]], [{ ...bridge, '3,64,0': 'stone' }, [3, 65, 0]],
    [{ ...fill('air', [3, 3], [62, 63], [0, 0]), ...fill('air', [4, 6], [40, 63], [0, 0]) }, [3, 62, 0]] // deeper behind the landing
  ].map(async ([cells, to, at], i) => {
    const got = await go(cells, to, { at })
    assert.deepEqual(got.said, ['ok', ''], `case ${i}`); assert.deepEqual(got.answer.data.cell, to); assert.ok(got.bot.low > Math.min(64, to[1]) - 0.1 && got.still, `case ${i}`)
    assert.ok(got.did.includes('client_command request_stats') && !got.did.includes('dig'))
  }))
})

test('walk refuses before the first step', async () => {
  const ring = (name, y0) => { const cells = fill(name, [-1, 1], [y0, 64], [-1, 1]); for (const y of [60, 61, 62, 63, 64]) delete cells[`0,${y},0`]; return cells }
  await Promise.all([[{}, [33, 64, 0], 'too_far'], [fill('stone', [-9, 9], [64, 68], [3, 3]), [0, 64, 5], 'not_in_sight'], [{}, [3, 66, 0], 'no_floor'],
    [{ '3,63,0': 'magma_block' }, [3, 64, 0], 'no_floor'], [{ '3,64,0': 'water' }, [3, 64, 0], 'no_floor'], [{ '3,64,0': ['oak_sign', { waterlogged: true }] }, [3, 64, 0], 'no_floor'],
    [ring('air', 60), [3, 64, 0], 'no_way'], [fill('air', [4, 14], [60, 63], [-1, 1]), [13, 60, 0], 'no_way'],
    [{ ...fill('stone', [-40, 1], [66, 66], [-40, 40]), ...fill('stone', [2, 9], [64, 64], [-40, 40]) }, [3, 65, 0], 'no_way'], // no room for the jump
    [{ ...fill('air', [2, 14], [61, 63], [-40, 40]), ...fill('glass', [2, 2], [65, 65], [-40, 40]) }, [8, 61, 0], 'no_way'] // glass above the way down
  ].map(async ([cells, to, reason], i) => {
    const got = await go(cells, to)
    assert.deepEqual(got.said, ['refused', reason], `case ${i}`); assert.ok(!got.did.includes('forward'), reason)
  }))
})

test('walk keeps her box away from what harms her', async () => {
  const pass = bad => ({ ...fill('stone', [2, 2], [64, 66], [-40, 40]), ...fill('air', [2, 2], [64, 66], [0, 0]), '3,64,1': bad })
  await Promise.all([[{ '6,64,4': 'lava' }, [6, 64, 3], 'not_safe'], [{ '7,63,1': 'lava' }, [6, 64, 0], 'not_safe'], [pass('fire'), [5, 64, 0], 'no_way'],
    [fill('blue_ice', [1, 6], [63, 63], [0, 0]), [6, 64, 0], 'no_floor'], [fill('slime_block', [1, 6], [63, 63], [-40, 40]), [8, 64, 0], 'no_way']
  ].map(async ([cells, to, reason], i) => {
    const got = await go(cells, to)
    assert.deepEqual(got.said, ['refused', reason], `case ${i}`); assert.ok(!got.did.includes('forward'), reason)
  }))
  const around = await go({ '3,64,0': 'lava' }, [6, 64, 0]); assert.deepEqual(around.said, ['ok', '']); assert.ok(!around.bot.touched.has('lava'))
  const away = await go({ '1,64,0': 'lava' }, [-3, 64, 0]); assert.deepEqual(away.said, ['ok', '']); assert.ok(!away.bot.touched.has('lava'))
})

test('a walk from the edge of a block starts with the block that holds her', async () => {
  const hole = fill('air', [0, 0], [34, 63], [0, 0])
  for (const to of [[-3, 64, 0], [3, 64, 0]]) {
    const got = await go(hole, to, { at: [0.8, 64, 0.5] })
    assert.deepEqual(got.said, ['ok', '']); assert.equal(got.bot.low, 64)
  }
  const post = await go({ '1,64,0': 'oak_fence' }, [3, 64, 0], { at: [1.5, 65.5, 0.5] }); assert.deepEqual(post.said, ['refused', 'no_start'])
  const wet = await go({ '1,64,0': 'water' }, [-3, 64, 0], { at: [0.8, 64, 0.5] }); assert.deepEqual(wet.said, ['refused', 'no_start'])
})

test('the place of a walk is the one of the server', async () => {
  const put = await go({}, [4, 64, 0], {}, { correct: { x: 1.5 } })
  assert.deepEqual([...put.said, put.answer.data.cell[0]], ['partial', 'not_there', 1])
  // Lava comes to her while the server answers.
  const hot = await go({}, [2, 64, 0], { during: bot => { const { write } = bot._client; bot._client.write = (...a) => { bot.cells.set('2,65,0', 'lava'); write(...a) } } })
  assert.deepEqual(hot.said, ['partial', 'not_there'])
  assert.deepEqual((await go({}, [2, 64, 0], {}, { silent: true })).said, ['unknown', 'no_confirmation'])
  assert.deepEqual((await go({}, [2, 64, 0], {}, { stuck: true })).said, ['refused', 'blocked'])
})

test('a way that changes stops her', async () => {
  const later = (ms, act) => ({ during: bot => setTimeout(() => act(bot), ms) })
  const set = (name, ...ranges) => bot => { for (const [cell, value] of Object.entries(fill(name, ...ranges))) bot.cells.set(cell, value) }
  const pit = await go({}, [8, 64, 0], later(500, set('air', [5, 5], [40, 63], [-9, 9])))
  assert.deepEqual(pit.said, ['partial', 'way_changed']); assert.equal(pit.bot.low, 64)
  const lava = await go({}, [8, 64, 0], later(500, set('lava', [6, 6], [64, 64], [-9, 9])))
  assert.deepEqual(lava.said, ['partial', 'way_changed']); assert.ok(!lava.bot.touched.has('lava') && lava.answer.data.cell[0] < 5)
  // The server moves her to the other side of a pit that the way does not cross.
  const moved = await go(fill('air', [-1, 12], [40, 63], [2, 4]), [10, 64, 0], later(500, bot => { bot.entity.position.z = 6.5; bot.entity.velocity.set(0, 0, 0) }))
  assert.deepEqual([...moved.said, moved.answer.data.cell[2]], ['partial', 'way_changed', 6]); assert.equal(moved.bot.low, 64)
  // It pushes her beside the way, to the edge of a pit: she does not go on.
  const pushed = await go(fill('air', [-1, 12], [40, 63], [1, 4]), [10, 64, 0], later(500, bot => { bot.entity.position.z = 1.15; bot.entity.velocity.z = 0.12 }))
  assert.equal(pushed.said[0], 'partial'); assert.equal(pushed.bot.low, 64)
  // The next cell of a bridge changes in the middle of a step.
  const bridge = { ...fill('air', [-9, 14], [40, 63], [-9, 9]), ...fill('stone', [0, 6], [63, 63], [0, 0]) }
  for (const [name, y] of [['lava', 64], ['air', 63]]) {
    const got = await go(bridge, [6, 64, 0], { during: bot => {
      const wait = setInterval(() => {
        const { x } = bot.entity.position
        if (x > 2.3 && x < 2.45) { clearInterval(wait); bot.cells.set(`3,${y},0`, name) }
      }, 5)
    } })
    assert.deepEqual(got.said, ['partial', 'way_changed'], name); assert.ok(got.bot.low === 64 && !got.bot.touched.has('lava'))
  }
  // Something comes into the cells that she would fall through, or to the place where she lands.
  const down = fill('air', [2, 3], [61, 63], [0, 0])
  await Promise.all([['2,62,0', 'lava', 1.2], ['2,62,0', 'lava', 1.4], ['2,62,0', 'cobweb', 1.4], ['2,61,0', 'fire', 1.4], ['2,60,0', 'magma_block', 1.4]].map(async ([cell, name, x]) => {
    const got = await go(down, [3, 61, 0], { at: [0.6, 64, 0.5], during: bot => bot.on('physicsTick', () => { if (bot.entity.position.x > x) bot.cells.set(cell, name) }) })
    assert.deepEqual(got.said, ['partial', 'way_changed'], `${name} ${cell}`); assert.ok(got.bot.low === 64 && !got.bot.touched.has(name), `${name} ${cell}`)
  }))
  // A strong push on it: she sneaks there, so she stays.
  const held = await go(bridge, [6, 64, 0], later(1000, bot => { bot.entity.velocity.z = 0.9 }))
  assert.equal(held.bot.low, 64)
  // The same push when she leaves, while a slow server closes her window.
  const left = new Visit(bridge, { silent: true }); await left.ask('open'); await sleep(200) // she stands after some ticks
  const { write } = left.bot._client; left.bot._client.write = (...a) => { left.bot.entity.velocity.z = 0.9; write(...a) }
  left.input.end(); assert.ok(await left.over()); assert.equal(left.bot.low, 64)
  for (const end of [visit => visit.input.end(), visit => visit.session.leave(), visit => visit.send('close')]) {
    for (const [name, args] of [['walk', { x: 6, y: 64, z: 0 }], ['place', { x: 2, y: 64, z: 0, block: 'dirt' }]]) {
      const visit = new Visit(bridge, { place: 'silent' }); await visit.ask('open'); await sleep(200); const asked = visit.act(name, args); await sleep(500)
      visit.bot.server.silent = true; const { write } = visit.bot._client
      visit.bot._client.write = (...a) => { visit.bot.entity.velocity.z = 0.9; write(...a) }
      end(visit); assert.equal(await asked, null); assert.ok(await visit.over()); assert.equal(visit.bot.low, 64, name)
    }
  }
})

test('a dig is ok only when the server changed the cell', async () => {
  const args = { x: 2, y: 64, z: 0, block: 'dirt' }; const cells = { '2,64,0': 'dirt' }
  for (const [dig, want] of [['break', ['ok', '']], ['many', ['ok', '']], ['refuse', ['refused', 'not_broken']],
    ['ack', ['refused', 'not_broken']], ['silent', ['unknown', 'no_confirmation']], ['other', ['refused', 'other_block']]]) {
    const got = await once(cells, { dig }, 'dig', args)
    assert.deepEqual(got.said, want, dig)
    if (want[1] === 'not_broken') assert.equal(got.bot.name(2, 64, 0), 'dirt') // the guess of the library is gone
  }
  // Another cause changes the block before her last hit: she stops, and the dig is not hers.
  for (const now of ['stone', 'air', 'water']) {
    const got = await once(cells, { meanwhile: now, dig: 'ack', digTime: 300 }, 'dig', args)
    assert.deepEqual([...got.said, got.answer.data.now], ['refused', 'other_block', now]); assert.ok(got.did.includes('stop_dig')); assert.equal(got.bot.name(2, 64, 0), now)
  }
})

test('a dig stops when its place is no longer safe', async () => {
  const put = (cell, name) => bot => bot.cells.set(cell, name)
  const pit = fill('air', [1, 1], [50, 62], [0, 0])
  await Promise.all([[{}, put('2,63,0', 'lava'), 'not_safe'], [{}, put('2,63,0', 'water'), 'not_safe'], [{}, put('1,64,0', 'sand'), 'not_safe'],
    [pit, bot => { bot.entity.position.x = 1.5 }, 'under_her']].map(async ([cells, change, reason], i) => {
    const got = await once(cells, { digTime: 600 }, 'dig', { x: 1, y: 63, z: 0, block: 'stone' }, { during: bot => setTimeout(() => change(bot), 200) })
    assert.deepEqual(got.said, ['refused', reason], `case ${i}`)
    assert.ok(got.did.includes('stop_dig') && got.bot.name(1, 63, 0) === 'stone' && got.bot.low === 64, `case ${i}`)
  }))
})

test('dig refuses before the first hit', async () => {
  const cells = { '2,64,0': 'snow_block', '3,64,3': 'bedrock', '2,63,0': 'dirt', '-2,64,0': 'dirt', '9,64,0': 'dirt', '0,64,-3': 'water', '-2,64,3': 'dirt', '-2,65,3': 'gravel', '1,64,-3': 'dirt', '2,64,3': ['oak_slab', { waterlogged: true }] }
  for (const [x, y, z, block, reason, server] of [[2, 64, 0, 'snow_block', 'ambiguous'], [-2, 64, 0, 'stone', 'other_block'], [3, 64, 3, 'bedrock', 'cannot_dig'],
    [0, 64, -3, 'water', 'cannot_dig'], [1, 64, -3, 'dirt', 'not_safe'], [-2, 64, 3, 'dirt', 'not_safe'], [2, 64, 3, 'oak_slab', 'not_safe'], [2, 63, 0, 'dirt', 'not_in_sight'], [9, 64, 0, 'dirt', 'too_far'], [0, 63, 0, 'stone', 'under_her'],
    [99, 64, 0, 'dirt', 'not_loaded'], [-2, 64, 0, 'dirt', 'too_slow', { digTime: 27000 }], [-2, 64, 0, 'dirt', 'cannot_dig', { digTime: Infinity }]]) {
    const got = await once(cells, server, 'dig', { x, y, z, block })
    assert.deepEqual(got.said, ['refused', reason], `${x},${y},${z}`); assert.ok(!got.did.includes('dig'), reason)
  }
  const roof = await once({ '0,67,0': 'pointed_dripstone', '0,68,0': 'stone' }, {}, 'dig', { x: 0, y: 68, z: 0, block: 'stone' }, { at: [0.25, 64, 0.5] })
  assert.deepEqual(roof.said, ['refused', 'not_safe']); assert.ok(!roof.did.includes('dig'))
  const held = await once(fill('air', [0, 0], [40, 63], [0, 0]), {}, 'dig', { x: 1, y: 63, z: 0, block: 'stone' }, { at: [0.8, 64, 0.5] })
  assert.deepEqual(held.said, ['refused', 'under_her'])
})

test('a refusal names no block that she cannot see or reach', async () => {
  const cells = { '2,62,0': 'diamond_ore', '3,62,0': 'bedrock', '9,64,0': 'gold_ore' }
  for (const [action, x, y, block, reason] of [['dig', 2, 62, 'dirt', 'not_in_sight'], ['dig', 2, 62, 'diamond_ore', 'not_in_sight'], ['dig', 3, 62, 'bedrock', 'not_in_sight'], ['dig', 9, 64, 'dirt', 'too_far'],
    ['place', 2, 62, 'dirt', 'not_in_sight'], ['place', 9, 64, 'dirt', 'too_far']]) {
    const got = await once(cells, {}, action, { x, y, z: 0, block })
    assert.deepEqual([...got.said, got.answer.data], ['refused', reason, {}], `${action} ${x} ${block}`)
  }
  const seen = await once({ '2,64,0': 'dirt' }, {}, 'dig', { x: 2, y: 64, z: 0, block: 'stone' })
  assert.deepEqual([...seen.said, seen.answer.data], ['refused', 'other_block', { now: 'dirt' }])
})

test('a part of a building stays, and look gives the block that she can dig', async () => {
  const cells = { '2,64,0': 'oak_log', '4,64,0': 'oak_log', '0,64,3': 'bricks', '4,64,3': 'bricks', '-2,64,2': 'crafting_table', '-4,64,-3': 'crafting_table', '2,62,0': 'gold_ore' }
  const server = { kept: ['2,64,0', '0,64,3', '4,64,3', '-2,64,2', '2,62,0', '-2,64,0'] }
  for (const [x, y, block, want] of [[2, 64, 'oak_log', ['refused', 'kept']], [2, 64, 'dirt', ['refused', 'other_block']], [2, 62, 'gold_ore', ['refused', 'not_in_sight']], [4, 64, 'oak_log', ['ok', '']]]) {
    const got = await once(y === 64 && x === 4 ? { '4,64,0': 'oak_log' } : cells, server, 'dig', { x, y, z: 0, block })
    assert.deepEqual(got.said, want, `${x},${y} ${block}`); assert.equal(got.did.includes('dig'), want[0] === 'ok')
  }
  const { answer } = await once(cells, server, 'look', {}); const seen = Object.fromEntries(answer.data.blocks.map(b => [b.name, b]))
  assert.deepEqual([seen.oak_log, seen.bricks, seen.crafting_table].map(b => [b.at, b.count]), [[[4, 64, 0], 2], [[0, 64, 3], 2], [[-2, 64, 2], 2]])
  const names = answer.data.blocks.map(b => b.name); assert.ok(names.indexOf('bricks') < names.indexOf('oak_log'), names.join())
  assert.deepEqual((await put({}, [-2, 64, 0], server)).said, ['ok', '']) // an empty place in a building is hers
})

/** The items of the bag: slots 9 to 35, and 36 to 44 for the hand. */
const bag = (name, count) => Object.fromEntries(Array.from({ length: 36 }, (_, i) => [i + 9, [name, count]]))
const take = (drops, { cells = {}, ...more } = {}, server = {}) => once(cells, { drops, ...server }, 'collect', {}, more)

test('collect takes what she sees near her, and tells what the bag gained', async () => {
  const wall = fill('stone', [-9, 9], [64, 67], [-4, -4])
  const got = await take([['dirt', 3, [4.5, 64, 0.5], 2000], ['coal', 2, [-3.5, 64, 2.5]], ['experience_orb', 1, [2.5, 64, 0.5]],
    ['diamond', 1, [0.5, 64, 9.5]], ['emerald', 1, [0.5, 64, -5.5]]], { cells: wall }, { mobs: [['item', 0.25, 0.25, [1.5, 64, 0.5]]] }) // the last one has no data yet
  assert.deepEqual(got.said, ['ok', '']); assert.deepEqual([got.answer.data.gained, got.answer.data.left], [{ dirt: 3, coal: 2 }, []])
  assert.deepEqual(got.answer.data.bag, { dirt: 8, coal: 2 }); assert.ok(!got.did.some(what => /^(dig|click|hand|swap)/.test(what)))
  const none = await take([['diamond', 1, [0.5, 64, 9.5]], ['emerald', 1, [0.5, 64, -5.5]]], { cells: wall })
  assert.deepEqual(none.said, ['refused', 'nothing_near']); assert.ok(!none.did.includes('forward'))
})

test('collect goes only where a walk goes', async () => {
  // One item lies on a post, so she takes it from beside it. The other one is in water.
  const cells = { '3,64,0': 'oak_fence', '-3,64,0': 'water' }
  const got = await take([['coal', 1, [3.5, 65.5, 0.5]], ['dirt', 1, [-2.5, 64, 0.5]]], { cells })
  assert.deepEqual(got.said, ['partial', 'not_reached']); assert.deepEqual([got.answer.data.gained, got.answer.data.left], [{ coal: 1 }, ['dirt']])
  assert.ok(!got.bot.touched.has('water'))
  const wet = await take([['dirt', 1, [-2.5, 64, 0.5]]], { cells }); assert.deepEqual(wet.said, ['refused', 'not_reached']); assert.ok(!wet.did.includes('forward'))
})

test('collect tells what the world did to an item or to her way', async () => {
  const gone = await take([['coal', 1, [6.5, 64, 0.5]], ['experience_orb', 1, [5.5, 64, 0.5]]], { during: bot => setTimeout(() => { delete bot.entities[2] }, 500) })
  assert.deepEqual(gone.said, ['partial', 'gone']); assert.deepEqual([gone.answer.data.gained, gone.answer.data.left, gone.answer.data.bag], [{}, [], { dirt: 5 }])
  // After a change on the way, she does not go to the next item.
  const lava = bot => setTimeout(() => { for (const cell of Object.keys(fill('lava', [5, 5], [64, 64], [-9, 9]))) bot.cells.set(cell, 'lava') }, 500)
  const cut = await take([['coal', 1, [6.5, 64, 0.5]], ['dirt', 1, [-6, 64, 0.5]]], { during: lava })
  assert.deepEqual(cut.said, ['partial', 'way_changed']); assert.deepEqual(cut.answer.data.left, ['coal', 'dirt']); assert.ok(!cut.bot.touched.has('lava'))
  assert.deepEqual((await take([['coal', 1, [2.5, 64, 0.5]]], {}, { noBag: true })).said, ['unknown', 'no_confirmation'])
  assert.deepEqual((await take([['coal', 1, [2.5, 64, 0.5]]], {}, { silent: true })).said, ['unknown', 'no_confirmation'])
})

test('collect counts what she took, also of a part of a stack and in the other hand', async () => {
  const part = await take([['dirt', 5, [3.5, 64, 0.5]]], {}, { bag: { ...bag('stone', 64), 20: ['dirt', 63] } })
  assert.deepEqual(part.said, ['partial', 'full_bag']); assert.deepEqual([part.answer.data.gained, part.answer.data.left], [{ dirt: 1 }, ['dirt']])
  const other = await take([['dirt', 3, [3.5, 64, 0.5]]], {}, { bag: { 45: ['dirt', 10] } })
  assert.deepEqual(other.said, ['ok', '']); assert.deepEqual([other.answer.data.gained, other.answer.data.bag], [{ dirt: 3 }, { dirt: 13 }])
  const only = await take([['dirt', 3, [3.5, 64, 0.5]]], {}, { bag: { ...bag('stone', 64), 45: ['dirt', 10] } }); assert.deepEqual(only.said, ['ok', ''])
})

test('collect tells that she walked, also when she comes back', async () => {
  const back = await take([['coal', 1, [6.5, 64, 0.5]]], { deadline_ms: 40000, during: bot => {
    const wait = setInterval(() => { if (bot.entity.position.x > 4) { clearInterval(wait); bot.drop('dirt', 1, [0.5, 64, 0.5], 60000); delete bot.entities[2] } }, 5)
  } })
  assert.equal(back.answer.data.cell[0], 0); assert.deepEqual(back.said, ['partial', 'not_reached']); assert.deepEqual(back.answer.data.left, ['dirt'])
})

test('collect takes an item on a post of 2 from beside it', async () => {
  const got = await take([['coal', 1, [3.5, 66, 0.5]]], { cells: fill('stone', [3, 3], [64, 65], [0, 0]) })
  assert.deepEqual(got.said, ['ok', '']); assert.deepEqual(got.answer.data.gained, { coal: 1 })
})

test('collect stops at a full bag and at its limits', async () => {
  const full = await take([['dirt', 1, [3.5, 64, 0.5]]], {}, { bag: bag('stone', 64) })
  assert.deepEqual(full.said, ['refused', 'full_bag']); assert.ok(!full.did.includes('forward'))
  const last = await take([['dirt', 1, [3.5, 64, 0.5]], ['dirt', 1, [-4.5, 64, 0.5]]], {}, { bag: { ...bag('stone', 64), 20: ['dirt', 63] } })
  assert.deepEqual(last.said, ['partial', 'full_bag']); assert.deepEqual([last.answer.data.gained, last.answer.data.left], [{ dirt: 1 }, ['dirt']])
  const names = Object.keys(registry.itemsByName).slice(100, 145); const high = names.map(name => [name, 1, [2.5, 67.5, 0.5]])
  const many = await take(high); assert.deepEqual(many.said, ['refused', 'limit']); assert.deepEqual([many.answer.data.left.length, many.answer.data.more], [40, 5])
  const few = await take(high.slice(0, 16)); assert.deepEqual(few.said, ['refused', 'not_reached'])
  for (const deadline_ms of [12500, 19000]) { // no time at all, and no time for 7 cells
    const late = await take([['dirt', 1, [7.5, 64, 0.5]]], { deadline_ms }); assert.deepEqual(late.said, ['refused', 'limit']); assert.ok(!late.did.includes('forward'))
  }
})

const put = (cells, [x, y, z], server = {}, { block = 'dirt', ...more } = {}) => once(cells, server, 'place', { x, y, z, block }, more)
const clicks = got => got.did.filter(what => what.startsWith('click'))

test('place clicks the side that she sees, and her hand is the one of the server', async () => {
  for (const [cells, cell, click] of [[{}, [2, 64, 0], 'click 2,63,0 0,1,0 0.5,1,0.5'], [{ '3,66,0': 'stone' }, [2, 66, 0], 'click 3,66,0 -1,0,0 0,0.5,0.5'],
    [{ '2,68,0': 'stone' }, [2, 67, 0], 'click 2,68,0 0,-1,0 0.5,0,0.5']]) {
    const got = await put(cells, cell)
    assert.deepEqual([...got.said, got.answer.data], ['ok', '', { cell, was: 'air', now: 'dirt' }]); assert.deepEqual(clicks(got), [click])
    assert.ok(got.did.lastIndexOf('clear') > got.did.indexOf(click))
  }
  // From the bag to a free slot of the hand, to the slot in use when none is free, and with no swap when it is there.
  const hotbar = Object.fromEntries(Array.from({ length: 9 }, (_, i) => [i + 36, ['stone', 1]]))
  for (const [slots, moves, stone] of [[{ 9: ['dirt', 2], 36: ['stone', 1] }, ['swap 9 1', 'hand 1'], 1], [{ 9: ['dirt', 2], ...hotbar }, ['swap 9 0', 'hand 0'], 9],
    [{ 9: ['dirt', 1], 40: ['dirt', 1] }, ['hand 4'], undefined], [{ 36: ['dirt', 1], 40: ['dirt', 1] }, ['hand 0'], undefined]]) {
    const visit = new Visit({}, { bag: slots }); await visit.ask('open')
    assert.deepEqual(said(await visit.act('place', { x: 2, y: 64, z: 0, block: 'dirt' })), ['ok', '']); assert.equal(visit.bot.controls.sneak, false)
    assert.deepEqual(visit.bot.did.filter(what => /^(swap|hand)/.test(what)), moves)
    const { hand, bag } = (await visit.act('look')).data; const more = moves[0] === 'hand 0' || moves[0] === 'hand 4'
    assert.deepEqual([hand, bag.dirt, bag.stone], [more ? null : 'dirt', 1, stone]); visit.input.end(); assert.ok(await visit.over())
  }
})

test('place puts a log, and tells the axis that the server gave it', async () => {
  for (const [cells, cell, axis, server] of [[{}, [2, 64, 0], 'y'], [{ '3,66,0': 'stone' }, [2, 66, 0], 'x'], [{ '0,66,3': 'stone' }, [0, 66, 2], 'z'], [{}, [2, 64, 0], 'x', { axis: 'x' }]]) {
    const got = await put(cells, cell, { bag: { 9: ['oak_log', 2] }, ...server }, { block: 'oak_log' })
    assert.deepEqual([...got.said, got.answer.data], ['ok', '', { cell, was: 'air', now: 'oak_log', axis }])
  }
})

const TABLE = { '2,64,0': 'crafting_table' }; const full = more => ({ bag: { ...bag('stone', 64), ...more } })
const craft = (item, count, server, { cells = {}, ...more } = {}) => once(cells, server, 'craft', { item, count }, more)
const touched = got => got.did.some(what => /^slot \d/.test(what))
/** No window is open on either side, and nothing is in the field or on the cursor. */
const closed = ({ bot }) => !bot.currentWindow && !bot.open && !bot.inventory.selectedItem && !bot.field().some(Boolean)

test('craft gives what the server put in the bag, and closes the window', async () => {
  const planks = await craft('oak_planks', 5, { bag: { 20: ['oak_log', 3], 36: ['dirt', 1] } }); const { data } = planks.answer
  assert.deepEqual([...planks.said, data.gained, data.used, data.lost, data.bag], ['ok', '', { oak_planks: 8 }, { oak_log: 2 }, [], { oak_log: 1, dirt: 1, oak_planks: 8 }])
  assert.ok(closed(planks) && !planks.did.some(what => what.startsWith('use')) && planks.bot.inventory.slots[20].name === 'oak_log')
  // Two stacks for one furnace, and buckets that stay in the field.
  for (const [item, slots, gained, left, count = 1] of [['furnace', { 9: ['cobblestone', 5], 40: ['cobblestone', 4] }, { furnace: 1 }, { cobblestone: 1 }],
    ['cake', { ...Object.fromEntries([9, 10, 11, 12, 13, 14].map(slot => [slot, ['milk_bucket', 1]])), 15: ['sugar', 4], 16: ['egg', 2], 17: ['wheat', 6] }, { bucket: 6, cake: 2 }, {}, 2]]) {
    const got = await craft(item, count, { bag: slots }, { cells: TABLE })
    assert.deepEqual(got.said, ['ok', ''], item); assert.deepEqual([got.answer.data.gained, got.answer.data.bag], [gained, { ...left, ...gained }]); assert.ok(closed(got) && !got.bot.fallen.length)
    assert.ok(got.did.some(what => what.startsWith('use 2,64,0')))
  }
  // The item is an ingredient too.
  const copy = await craft('netherite_upgrade_smithing_template', 3, { bag: { 9: ['netherite_upgrade_smithing_template', 1], 10: ['diamond', 14], 11: ['netherrack', 2] } }, { cells: TABLE })
  assert.deepEqual([...copy.said, copy.answer.data.gained, copy.answer.data.used, copy.answer.data.lost, copy.answer.data.bag], ['ok', '', { netherite_upgrade_smithing_template: 4 },
    { netherite_upgrade_smithing_template: 2, diamond: 14, netherrack: 2 }, [], { netherite_upgrade_smithing_template: 3 }])
  // Another player gives her planks and a log with the click on the result (the fourth one): she did not make them.
  const gift = await craft('oak_planks', 8, { bag: { 9: ['oak_log', 2] }, onClick: (bot, i) => { if (i === 4) { bot.put(30, 'oak_planks', 4); bot.put(31, 'oak_log', 1) } } })
  assert.deepEqual([...gift.said, gift.answer.data.gained, gift.answer.data.used, gift.answer.data.bag], ['ok', '', { oak_planks: 8 }, { oak_log: 2 }, { oak_log: 1, oak_planks: 12 }])
  // A slow server, which sends the slots two times after the first result, and a field that is not empty at the start.
  const slow = await craft('torch', 8, { slow: 60, bag: { 2: ['dirt', 1], 9: ['coal', 2], 10: ['stick', 2] } })
  assert.deepEqual([...slow.said, slow.answer.data.bag], ['ok', '', { torch: 8, dirt: 1 }])
  // Directly after a place she still sneaks on the server.
  const visit = new Visit({ '2,64,0': 'crafting_table' }, { bag: { 9: ['cobblestone', 9], 36: ['dirt', 2] } }); await visit.ask('open')
  assert.deepEqual(said(await visit.act('place', { x: 0, y: 64, z: 2, block: 'dirt' })), ['ok', '']); assert.deepEqual(said(await visit.act('craft', { item: 'furnace', count: 1 })), ['ok', ''])
  visit.input.end(); assert.ok(await visit.over())
})

test('recipe tells what is missing, and moves nothing', async () => {
  const wall = fill('stone', [1, 1], [64, 67], [-9, 9]); const slabs = Object.fromEntries(['2,65,0', '1,64,0', '3,64,0', '2,64,1', '2,64,-1'].map(cell => [cell, 'oak_slab']))
  for (const [item, count, slots, want, cells] of [['oak_planks', 5, { 9: ['oak_log', 1] }, { needs: { oak_log: 2 }, missing: { oak_log: 1 }, makes: 8, table: 'none' }],
    ['crafting_table', 1, { 9: ['spruce_planks', 3], 10: ['birch_planks', 4] }, { needs: { spruce_planks: 4 }, missing: { spruce_planks: 1 }, makes: 1, table: 'none' }],
    ['netherite_upgrade_smithing_template', 3, {}, { needs: { netherite_upgrade_smithing_template: 1, diamond: 14, netherrack: 2 }, missing: { netherite_upgrade_smithing_template: 1, diamond: 14, netherrack: 2 }, makes: 4, table: 'missing' }],
    ['torch', 4, { 9: ['coal', 1], 45: ['stick', 9] }, { needs: { coal: 1, stick: 1 }, missing: { stick: 1 }, makes: 4, table: 'none' }], // `craft` takes nothing from the other hand
    ...[[TABLE, 'near'], [{}, 'missing'], [{ '6,64,0': 'crafting_table' }, 'missing'], [{ ...wall, ...TABLE }, 'missing'], [{ ...TABLE, ...slabs }, 'missing']]
      .map(([cells, table]) => ['furnace', 1, { 9: ['cobblestone', 8] }, { needs: { cobblestone: 8 }, missing: {}, makes: 1, table }, cells])]) {
    const got = await once(cells ?? {}, { bag: slots }, 'recipe', { item, count })
    assert.deepEqual([...got.said, got.answer.data], ['ok', '', want]); assert.ok(!touched(got) && !got.did.some(what => what.startsWith('use')))
  }
  for (const [item, count, reason] of [['dirt', 1, 'no_recipe'], ['snow_block', 1, 'ambiguous'], ['birch_boat', 1, 'ambiguous'], ['constructor', 1, 'bad_args'], ['stick', 0, 'bad_args'], ['stick', 65, 'bad_args']]) {
    for (const name of ['recipe', 'craft']) assert.deepEqual((await once({}, {}, name, { item, count })).said, ['refused', reason], item)
  }
})

test('craft refuses with nothing moved', async () => {
  const stones = { bag: { 9: ['cobblestone', 8] } }
  await Promise.all([['window_open', { window: { id: 5 } }], ['too_slow', {}, { deadline_ms: 16500 }], ['missing', { bag: { 9: ['cobblestone', 7] } }], ['no_table', {}, { cells: {} }],
    ['not_opened', { table: null }], ['not_opened', { table: 'minecraft:generic_9x3' }]].map(async ([reason, server, more]) => {
    const got = await craft('furnace', 1, { ...stones, ...server }, { cells: TABLE, ...more })
    assert.deepEqual(got.said, ['refused', reason]); assert.ok(!touched(got) && (server.window || closed(got)), reason)
    if (reason === 'missing') assert.deepEqual(got.answer.data, { needs: { cobblestone: 8 }, missing: { cobblestone: 1 }, makes: 1, table: 'near' })
  }))
})

test('a window that opens late does not stay', async () => {
  const visit = new Visit(TABLE, { table: null, late: true, bag: { 9: ['cobblestone', 8] } }); await visit.ask('open')
  assert.deepEqual(said(await visit.act('craft', { item: 'furnace', count: 1 })), ['refused', 'not_opened']); assert.equal(visit.bot.currentWindow, null)
  visit.input.end(); assert.ok(await visit.over())
})

test('a craft that stops half-way gives the things back and tells it', async () => {
  const at = (n, act) => ({ onClick: (bot, i) => i === n ? act(bot) : undefined }); const two = { bag: { 9: ['coal', 1], 10: ['stick', 1] } }
  await Promise.all([['no_result', { ...two, offers: null }, [], { offered: null }], ['other_result', { ...two, offers: ['stick', 1] }, [], { offered: 'stick' }],
    ['not_moved', { ...two, ...at(2, () => false) }], ['window_changed', { ...two, ...at(2, bot => { bot.currentWindow = {}; bot.foreign = true; return false }) }], ['missing', { ...two, ...at(2, bot => { bot.put(10) }) }, ['stick']],
    ['full_bag', full({ 20: ['coal', 2], 21: ['stick', 2] })], // the rest of each stack keeps its slot
    // Something else comes into the free slot: the coal has no place, then a part of the torches.
    ['full_bag', { ...full({ 20: ['coal', 1], 21: ['stick', 2] }), ...at(2, bot => bot.put(20, 'dirt', 1)) }, ['coal']],
    ['full_bag', { ...full({ 20: ['coal', 2], 21: ['stick', 2] }), ...at(2, bot => bot.put(20, 'dirt', 1)) }, ['coal']],
    ['full_bag', { ...full({ 20: ['coal', 1], 21: ['stick', 2], 45: ['coal', 64] }), ...at(2, bot => bot.put(20, 'dirt', 1)) }, ['coal']], // the other hand is full
    ['dropped', { ...full({ 20: ['coal', 1], 21: ['stick', 1], 22: ['torch', 62] }), ...at(5, bot => { bot.put(20, 'dirt', 1); bot.put(21, 'dirt', 1) }) }, ['torch']],
    ['too_slow', { ...two, slow: 2500 }, [], {}, { deadline_ms: 17200 }]].map(async ([reason, server, lost = [], also = {}, more = {}]) => {
    const got = await craft('torch', 4, server, more); const { data } = got.answer
    assert.deepEqual(got.said, ['partial', reason]); assert.deepEqual([data.lost, [...new Set(got.bot.fallen)]], [lost, lost[0] === 'stick' ? [] : lost], reason); assert.ok(closed(got), reason)
    for (const [key, value] of Object.entries(also)) assert.equal(data[key], value)
    if (!lost.length) assert.deepEqual([data.gained, data.used, data.bag.coal], [{}, {}, server.bag[9][0] === 'coal' ? 1 : 2], reason)
  }))
  // The coal goes back to the stack in the other hand.
  const other = await craft('torch', 4, { bag: { ...two.bag, 45: ['coal', 5] }, offers: null })
  assert.deepEqual([...other.said, other.answer.data.lost, other.answer.data.bag], ['partial', 'no_result', [], { coal: 6, stick: 1 }])
  // The planks do not go on a stack that has a name of its own.
  const named = await craft('oak_planks', 4, full({ 20: ['oak_log', 2], 21: ['oak_planks', 1] }), { during: bot => { bot.inventory.slots[21].components = [{ type: 'custom_name' }] } })
  assert.deepEqual([...named.said, named.answer.data.lost], ['partial', 'full_bag', []])
  // The second time has no result: the first one stays.
  const first = await craft('torch', 8, { bag: { 9: ['coal', 2], 10: ['stick', 2] }, onClick: (bot, i) => { if (i === 8) bot.server.offers = null } })
  assert.deepEqual(first.said, ['partial', 'no_result']); assert.deepEqual([first.answer.data.gained, first.answer.data.used, first.answer.data.bag], [{ torch: 4 }, { coal: 1, stick: 1 }, { coal: 1, stick: 1, torch: 4 }])
  // The last item of a stack makes room, and so does a stack that is not full.
  for (const slots of [{ 20: ['oak_log', 1] }, { 20: ['oak_log', 2], 21: ['oak_planks', 60] }]) assert.deepEqual((await craft('oak_planks', 4, full(slots))).said, ['ok', ''])
  for (const server of [{ deaf: true }, { silent: true }, at(2, bot => { bot.server.deaf = true }), at(5, () => false)]) assert.deepEqual((await craft('torch', 4, { ...two, ...server })).said, ['unknown', 'no_confirmation'])
})

test('place refuses before she moves her hand', async () => {
  const wall = fill('stone', [1, 1], [64, 67], [-9, 9]); const mob = (...one) => ({ mobs: [one] })
  for (const [cells, cell, reason, more, server] of [[{ '2,64,0': 'short_grass' }, [2, 64, 0], 'not_free'], [{ '2,64,0': 'water' }, [2, 64, 0], 'not_free'], [{}, [7, 64, 0], 'too_far'], [{}, [99, 64, 0], 'not_loaded'],
    [wall, [2, 64, 0], 'not_in_sight'], [{}, [0, 65, 0], 'covered'], [{}, [1, 64, 0], 'covered', { at: [0.8, 64, 0.5] }],
    [{}, [2, 64, 0], 'covered', {}, mob('pig', 0.9, 0.9, [3.2, 63.5, 0.5])], [{}, [2, 64, 0], 'covered', {}, { drops: [['coal', 1, [2.1, 64, 0.9], 9000]] }],
    [{}, [2, 64, 0], 'covered', {}, mob('painting', 0.5, 0.5, [2.97, 65.5, 0.5])], [{}, [4, 64, 0], 'covered', {}, mob('painting', 0.5, 0.5, [2, 64, 0])],
    [{}, [2, 64, 0], 'window_open', {}, { window: {} }], [{ '2,63,0': 'farmland', '3,64,0': 'stone' }, [2, 64, 0], 'not_safe'], [{ '3,64,0': 'cactus' }, [2, 64, 0], 'not_safe'],
    [{}, [2, 66, 0], 'no_neighbour'], [{ '2,63,0': 'oak_slab' }, [2, 64, 0], 'no_neighbour'], [{ '2,64,0': 'chest' }, [2, 65, 0], 'no_neighbour'],
    [{ '1,66,0': 'stone' }, [2, 66, 0], 'no_neighbour'], [{ '5,66,0': 'stone' }, [4, 66, 0], 'no_neighbour'], // behind the block, and too far for her arm
    [{}, [2, 64, 0], 'too_slow', { deadline_ms: 10500 }], [{}, [2, 64, 0], 'not_in_bag', { block: 'gold_block' }], [{}, [2, 64, 0], 'ambiguous', { block: 'birch_planks' }],
    ...['gravel', 'oak_door', 'white_bed', 'sunflower', 'water', 'oak_stairs', 'barrel', 'white_carpet', 'torch', 'tnt', 'sponge', 'wet_sponge', 'redstone_block', 'ice', 'magma_block', 'stick', 'constructor']
      .map(block => [{}, [2, 64, 0], 'cannot_place', { block }])]) {
    const got = await put(cells, cell, server, more); const what = `${reason} ${more?.block ?? cell}`
    assert.deepEqual(got.said, ['refused', reason], what); assert.ok(!got.did.some(did => /^(click|hand|swap)/.test(did)), what)
  }
})

test('a place is ok only when the server put the block there and took it from her hand', async () => {
  await Promise.all([['refuse', ['refused', 'not_placed'], 'air'], ['other', ['refused', 'not_placed'], 'cobblestone'], ['theirs', ['unknown', 'no_confirmation']],
    ['spent', ['unknown', 'no_confirmation']], ['elsewhere', ['unknown', 'no_confirmation']], ['silent', ['unknown', 'no_confirmation']]].map(async ([place, want, now]) => {
    const got = await put({}, [2, 64, 0], { place }); assert.deepEqual(got.said, want, place); assert.equal(got.answer.data.now, now, place)
  }))
})

test('place looks again after the server answered for her hand', async () => {
  const stone = { '3,66,0': 'stone' }; const drop = bot => bot.drop('coal', 1, [2.5, 66, 0.5], 9000)
  for (const [change, reason, server] of [[bot => bot.cells.set('2,66,0', 'dirt'), 'not_free'], [bot => bot.cells.delete('3,66,0'), 'no_neighbour'], [drop, 'covered'],
    [bot => { bot.entity.position.x = -4 }, 'too_far'], [bot => { bot.put(36); bot.put(9) }, 'not_in_hand'], [() => {}, 'not_in_hand', { keepsHand: true, bag: { 40: ['dirt', 1] } }]]) {
    const got = await put(stone, [2, 66, 0], { slow: 300, ...server }, { during: bot => setTimeout(() => change(bot), 150) })
    assert.deepEqual(got.said, ['refused', reason]); assert.deepEqual(clicks(got), [], reason)
  }
  const none = await put({}, [2, 64, 0], { silent: true }); assert.deepEqual(none.said, ['unknown', 'no_confirmation']); assert.deepEqual(clicks(none), [])
})

test('a click on a block that reacts places, and opens nothing', async () => {
  for (const name of ['barrel', 'crafting_table', 'furnace', 'note_block']) {
    const got = await put({ '2,64,0': name }, [2, 65, 0]); assert.deepEqual(got.said, ['ok', ''], name)
    assert.ok(clicks(got)[0].startsWith('click 2,64,0') && !got.did.includes('open'), name)
  }
})

const corners = ([x, y, z], [to_x, to_y, to_z]) => ({ x, y, z, to_x, to_y, to_z })
const build = (cells, from, to, server = {}, { block = 'dirt', ...more } = {}) => once(cells, { bag: { 9: [block, 16] }, ...server }, 'build', { ...corners(from, to), block }, more)
const sum = (placed, had, undone, block = 'dirt') => ({ block, placed, had, undone })
/** The cells that she clicked for, in order. */
const order = got => clicks(got).map(what => { const [base, face] = what.split(' ').slice(1).map(one => one.split(',').map(Number)); return base.map((n, i) => n + face[i]).join() })

test('build fills a row, a wall and a floor, the lowest and the farthest cell first', async () => {
  const back = fill('stone', [-1, 1], [64, 65], [3, 3]); const shelf = fill('stone', [0, 0], [64, 64], [2, 3]); const step = { '0,64,0': 'stone' }
  for (const [cells, from, to, want, more] of [[{}, [-1, 64, 2], [2, 64, 2], '2,64,2 -1,64,2 1,64,2 0,64,2'], [{}, [2, 64, 2], [-1, 64, 2], '2,64,2 -1,64,2 1,64,2 0,64,2'],
    [back, [-1, 65, 2], [1, 64, 2], '-1,64,2 1,64,2 0,64,2 -1,65,2 1,65,2 0,65,2'], [shelf, [0, 65, 2], [0, 65, 3], '0,65,3 0,65,2'], // the near one first hides the other one
    [fill('stone', [0, 0], [64, 66], [3, 3]), [0, 64, 2], [0, 66, 2], '0,64,2 0,65,2 0,66,2'],
    [step, [-1, 64, 2], [1, 66, 2], '-1,64,2 1,64,2 0,64,2 -1,65,2 1,65,2 0,65,2 -1,66,2 1,66,2 0,66,2', { at: [0.5, 65, 0.5] }],
    [{}, [-1, 64, 2], [1, 64, 4], '-1,64,4 1,64,4 0,64,4 -1,64,3 1,64,3 0,64,3 -1,64,2 1,64,2 0,64,2']]) {
    const got = await build(cells, from, to, {}, more); const all = want.split(' ')
    assert.deepEqual([...got.said, got.answer.data], ['ok', '', sum(all.length, 0, 0)]); assert.deepEqual(order(got), all)
    assert.deepEqual([all.every(cell => got.bot.cells.get(cell) === 'dirt'), got.bot.heldItem?.count ?? 0, got.did.includes('forward')], [true, 16 - all.length, false])
  }
})

test('the same build again goes on with the rest, and a done one costs nothing', async () => {
  const visit = new Visit({}, { bag: { 9: ['dirt', 1], 10: ['dirt', 1] } }); await visit.ask('open')
  const again = async () => { const { status, reason, data } = await visit.act('build', { ...corners([-1, 64, 2], [2, 64, 2]), block: 'dirt' }); return [status, reason, data] }
  assert.deepEqual(await again(), ['partial', 'not_in_bag', sum(2, 0, 2)]); assert.deepEqual(await again(), ['refused', 'not_in_bag', sum(0, 2, 2)])
  visit.bot.put(12, 'dirt', 3); assert.deepEqual(await again(), ['ok', '', sum(2, 2, 0)])
  const count = visit.bot.did.length; assert.deepEqual(await again(), ['ok', '', sum(0, 4, 0)]); assert.equal(visit.bot.did.length, count)
  visit.input.end(); assert.ok(await visit.over())
  const far = fill('dirt', [4, 6], [64, 64], [2, 2]); assert.deepEqual((await build(far, [3, 64, 2], [6, 64, 2])).answer.data, sum(1, 3, 0)) // she sees them, and they need no hand
  assert.deepEqual((await build({ '0,70,0': 'dirt' }, [0, 70, 0], [0, 70, 0])).answer.data, sum(0, 1, 0)) // in reach, and above what `look` reads
  const taken = bot => setTimeout(() => bot.cells.set('2,64,2', 'dirt'), 150) // another player puts the block that she is about to put
  const got = await build({}, [-1, 64, 2], [2, 64, 2], { slow: 300 }, { during: taken }); assert.deepEqual([...got.said, got.answer.data], ['ok', '', sum(3, 1, 0)])
})

test('build skips a cell that cannot take a block, and never digs', async () => {
  const wall = fill('stone', [-9, 9], [64, 67], [1, 1]); const row = [[-1, 64, 2], [2, 64, 2]]; const pig = { mobs: [['pig', 0.9, 0.9, [0.5, 64, 2.5]]] }
  for (const [cells, [from, to], reason, counts, server, more] of [[{ '0,64,2': 'stone' }, row, 'not_free', [3, 0, 1]], [{ '0,64,2': 'short_grass', '1,64,2': 'dirt' }, row, 'not_free', [2, 1, 1]],
    [fill('stone', [-1, 2], [64, 64], [2, 2]), row, 'not_free', [0, 0, 4]], [{}, [[0, 64, 0], [1, 64, 0]], 'covered', [1, 0, 1]], [{}, row, 'covered', [3, 0, 1], pig],
    [{}, [[2, 64, 2], [5, 64, 2]], 'too_far', [3, 0, 1]], [{}, [[-8, 64, 2], [7, 64, 2]], 'too_far', [9, 0, 7]], [{}, [[40, 64, 2], [41, 64, 2]], 'not_loaded', [0, 0, 2]],
    [{ ...wall, '0,64,2': 'dirt' }, row, 'not_in_sight', [0, 0, 4]], // no count of a block that something hides
    [fill('dirt', [0, 0], [65, 65], [2, 3]), [[0, 65, 2], [0, 65, 3]], 'not_in_sight', [0, 1, 1]],
    [fill('dirt', [9, 12], [64, 64], [2, 2]), [[9, 64, 2], [12, 64, 2]], 'too_far', [0, 2, 2]], // she knows no more than `look` tells
    [{ '-1,63,2': 'farmland' }, row, 'not_safe', [3, 0, 1]], [{}, [[-1, 66, 2], [2, 66, 2]], 'no_neighbour', [0, 0, 4]], [{}, [[0, 64, 2], [0, 66, 2]], 'no_neighbour', [2, 0, 1]],
    [{}, row, 'window_open', [0, 0, 4], { window: {} }], [{}, row, 'not_in_bag', [0, 0, 4], { bag: {} }], [{}, row, 'not_in_hand', [0, 0, 4], { keepsHand: true, bag: { 40: ['dirt', 9] } }],
    [{}, row, 'too_slow', [0, 0, 4], {}, { deadline_ms: 10500 }], [{}, row, 'not_placed', [2, 0, 2], { at: { '1,64,2': 'refuse' } }]]) {
    const got = await build(cells, from, to, server, more); const what = `${reason} ${counts}`
    assert.deepEqual([...got.said, got.answer.data], [counts[0] ? 'partial' : 'refused', reason, sum(...counts)], what)
    assert.ok(!got.did.includes('dig') && !got.did.includes('forward') && Object.entries(cells).every(([cell, name]) => got.bot.cells.get(cell) === name), what)
    if (!counts[0] && reason !== 'not_in_hand') assert.ok(!got.did.some(did => /^(click|hand|swap)/.test(did)), what)
  }
})

test('build refuses more than 16 cells, a thick shape and a block that place does not take', async () => {
  for (const [from, to, reason, block, cells] of [[[-8, 64, 2], [8, 64, 2], 'too_many'], [[-2, 64, 2], [2, 67, 2], 'too_many'], [[1, 64, 2], [2, 65, 3], 'not_flat'],
    [[-30000000, -2048, -30000000], [30000000, 2047, -30000000], 'too_many'], [[1, 64, 2], [2, 64, 2], 'ambiguous', 'birch_planks', fill('birch_planks', [1, 2], [64, 64], [2, 2])],
    [[1, 64, 2], [2, 64, 2], 'cannot_place', 'chest', fill('chest', [1, 2], [64, 64], [2, 2])]]) {
    const got = await build(cells ?? {}, from, to, {}, { block }); assert.deepEqual([...got.said, got.answer.data], ['refused', reason, {}]); assert.deepEqual(clicks(got), [])
  }
})

test('build keeps the time that a place needs, and an unknown block ends it', async () => {
  const late = await build({}, [-1, 64, 2], [1, 64, 4], { slow: 200 }, { deadline_ms: 11700 }); const { placed, undone } = late.answer.data
  assert.deepEqual(late.said, ['partial', 'too_slow']); assert.ok(placed > 0 && placed < 9 && placed + undone === 9 && clicks(late).length === placed, placed)
  const lost = await build({}, [-1, 64, 2], [2, 64, 2], { at: { '1,64,2': 'silent' } }); assert.deepEqual([...lost.said, lost.answer.data], ['unknown', 'no_confirmation', {}]); assert.equal(clicks(lost).length, 3)
  const log = await build({}, [0, 64, 2], [0, 65, 2], {}, { block: 'oak_log' }); assert.deepEqual([...log.said, log.answer.data], ['ok', '', sum(2, 0, 0, 'oak_log')])
})

test('arguments that do not fit do nothing', async () => {
  for (const [name, args] of [['walk', { x: 1, y: 64 }], ['walk', { x: 1.5, y: 64, z: 0 }], ['walk', { x: '1', y: 64, z: 0 }], ['look', { far: true }], ['collect', { x: 1 }], ['place', { x: 1, y: 64, z: 0 }], ['build', { x: 1, y: 64, z: 0, block: 'dirt' }], ['craft', { item: 'stick' }], ['recipe', { item: 'stick', count: '1' }],
    ['dig', { x: 1, y: 64, z: 0, block: 7 }], ['walk', { x: 1, y: 64, z: 0, dig: true }]]) {
    assert.deepEqual((await once({}, {}, name, args)).said, ['refused', 'bad_args'])
  }
  assert.deepEqual((await once({}, {}, 'constructor', {})).said, ['refused', 'unknown_action'])
})

test('each end stops the action, leaves the server and gives no late answer', async () => {
  const ends = { eof: v => v.input.end(), signal: v => v.session.leave(), second: v => v.send('close'), garbage: v => v.input.write('{}\n') }
  const kicks = { kicked: v => v.bot.emit('kicked', PRIVATE), connection: v => v.bot.end(), dead: v => v.bot.emit('death') }
  for (const [name, args] of [['walk', { x: 9, y: 64, z: 0 }], ['dig', { x: 2, y: 64, z: 0, block: 'dirt' }],
    ['collect', {}], ['place', { x: 2, y: 64, z: 0, block: 'dirt' }], ['build', { ...corners([2, 64, 0], [2, 64, 1]), block: 'dirt' }], ['craft', { item: 'oak_planks', count: 64 }]]) {
    for (const [what, end] of Object.entries({ ...ends, ...kicks, deadline: null })) {
      const visit = new Visit(name === 'dig' ? { '2,64,0': 'dirt' } : {}, { digTime: 600, place: 'silent', drops: [['coal', 1, [7.5, 64, 0.5]]], bag: { 9: ['dirt', 5], 10: ['oak_log', 64] } }); await visit.ask('open')
      // An action that does not fit in its time is refused, so for each other one the test gives the end.
      const more = end || name !== 'walk' ? {} : { deadline_ms: 300 }
      if (!end && name === 'dig') visit.bot.server.dig = 'silent'
      const answer = visit.act(name, args, more)
      if (name === 'craft') for (let i = 0; i < 500 && visit.bot.clicks < 2; i++) await sleep(2) // things are in the field and on the cursor
      else await sleep(100)
      if (!end && name !== 'walk') visit.session.over.abort('deadline')
      end?.(visit)
      assert.deepEqual(said(await answer), what in ends ? null : ['unknown', what], `${name} ${what}`)
      assert.ok(await visit.over(), `${name} ${what}`)
      const { did } = visit.bot; const last = Math.max(did.lastIndexOf('forward'), did.lastIndexOf('dig'), did.findLastIndex(what => /^(click|slot \d)/.test(what)))
      assert.ok(last >= 0 && did.lastIndexOf('clear') > last && did.lastIndexOf('stop_dig') > last, `${name} ${what}`)
      if (what !== 'connection') assert.deepEqual(visit.bot.fallen, [], `${name} ${what}`) // the field is empty before she leaves
      const count = did.length; await sleep(60); assert.equal(did.length, count, `${name} ${what} goes on`)
    }
  }
})

test('a frame of another visit, or out of its turn, ends the visit with no action', async () => {
  for (const more of [{ visit: 'v2' }, { session: 's2' }, { generation: 'g2' }, { seq: 5 }, { v: 2 }, { deadline_ms: 0 }, { extra: 1 }, { action: { name: 'look', args: [] } }]) {
    const visit = new Visit({}); await visit.ask('open')
    assert.equal(await visit.act('look', {}, more), null); assert.ok(await visit.over())
  }
  const long = new Visit({}); assert.equal(await long.ask('open', { generation: 'g'.repeat(4096) }), null); assert.equal(long.bot, undefined)
  const early = new Visit({}); assert.equal(await early.act('look'), null); assert.equal(early.bot, undefined)
})
