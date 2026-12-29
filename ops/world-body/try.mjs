// One run of the supervisor and the body on a real server: `node try.mjs SERVER_FOLDER JAVA JAR`.
// (MEMORY_MB in the environment changes the memory limit of the body).
//
// SERVER_FOLDER is a throwaway Paper server on loopback, with ViaVersion and ViaBackwards, `online-mode=false`,
// `level-type=minecraft\:flat` and an accepted EULA. This script starts the server, builds a platform in the air, and
// asks the server about each result. It ends the server in each case. First run `npm ci --ignore-scripts` in `body/`.
// It prints one line for each check, and `RESULT PASS` with exit code 0 when all are correct.
import { spawn } from 'node:child_process'
import { appendFileSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import net from 'node:net'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { createInterface } from 'node:readline'
import { setTimeout as sleep } from 'node:timers/promises'

const [folder, java, jar] = process.argv.slice(2).map(path => resolve(path))
if (!jar) throw new Error('use: node try.mjs SERVER_FOLDER JAVA JAR')
const PORT = Number(readFileSync(join(folder, 'server.properties'), 'utf8').match(/^server-port=(\d+)/m)[1])
const THROTTLE = 4500 // Paper refuses a second connection in 4 seconds
const NAME = 'NamiTrial'; const SECRET = 'words-of-a-player'
const t0 = performance.now(); const results = {}
const say = (...words) => console.log(((performance.now() - t0) / 1000).toFixed(1).padStart(6), ...words)
const mark = (name, ok, more = '') => { results[name] = !!ok; say(ok ? '[OK]' : '[BAD]', name, more) }

const temp = mkdtempSync(join(tmpdir(), 'world-body-')); const here = import.meta.dirname
writeFileSync(join(temp, 'body.json'), JSON.stringify({ port: PORT, username: NAME, keep: join(temp, 'keep.json') }))
writeFileSync(join(temp, 'keep.json'), '[[2, 101, 0]]') // the oak fence
writeFileSync(join(temp, 'config.json'), JSON.stringify({
  socket: join(temp, 'body.sock'), lock: join(temp, 'player.lock'), peer_uid: process.getuid(), generation: 'trial',
  memory_mb: Number(process.env.MEMORY_MB ?? 256),
  command: [process.execPath, join(here, 'body/body.mjs'), join(temp, 'body.json')]
}))

let server; let out = ''; let all = ''
const order = text => server.stdin.write(text + '\n')
/** Send a command to the console and give the match in the lines that come after it. */
async function ask (text, pattern, ms = 4000) {
  const from = out.length; if (text) order(text)
  for (let i = 0; i < ms; i += 50) { const found = out.slice(from).match(pattern); if (found) return found; await sleep(50) }
  return null
}
const isBlock = async (at, name) => !!await ask(`execute if block ${at.join(' ')} ${name}`, /Test passed/, 2000)
const place = async () => (await ask(`data get entity ${NAME} Pos`, /entity data: \[([-\d.]+)d, ([-\d.]+)d, ([-\d.]+)d\]/))?.slice(1).map(Number)
const online = async () => !!await ask('list', new RegExp(`players online:.*${NAME}`), 700)

/** The bot's end of one stream. `ask` gives [status reason, data, seconds]. */
class Visit {
  constructor () {
    this.who = { v: 1, generation: 'trial', session: '', visit: 'try' }; this.seq = 0; this.waiting = null
    this.socket = net.connect(join(temp, 'body.sock')); this.socket.on('error', () => {})
    const lines = createInterface({ input: this.socket })
    lines.on('error', () => {}); lines.on('line', line => { all += line; this.waiting?.(JSON.parse(line)) })
    // `lines` gives no `close` when this side ends the socket.
    this.socket.on('close', () => { this.closed = true; this.waiting?.({ status: 'closed', data: {} }) })
  }

  async ask (op, more = {}) {
    const begin = performance.now()
    const request = { ...this.who, op, seq: this.seq++, deadline_ms: 30000, ...more }
    const answer = await new Promise(resolve => {
      this.waiting = resolve; if (this.closed) resolve({ status: 'closed', data: {} })
      this.socket.write(JSON.stringify(request) + '\n')
    })
    this.waiting = null
    if (answer.status !== 'closed') appendFileSync(join(temp, 'answers.jsonl'), JSON.stringify([request, answer]) + '\n')
    if (op === 'open') this.who.session = answer.session
    return [`${answer.status} ${answer.reason ?? ''}`.trim(), answer.data, ((performance.now() - begin) / 1000).toFixed(1)]
  }

  act (name, args = {}, more = {}) { return this.ask('act', { action: { name, args }, ...more }) }
  walk (x, y, z, more) { return this.act('walk', { x, y, z }, more) }
  place (x, y, z, block) { return this.act('place', { x, y, z, block }) }
  craft (item, count, more) { return this.act('craft', { item, count }, more) }
  build ([x, y, z], [to_x, to_y, to_z], block) { return this.act('build', { x, y, z, to_x, to_y, to_z, block }) }
  dig (x, y, z, block, more) { return this.act('dig', { x, y, z, block }, more) }
}

async function expect (name, asked, want, also = () => true) {
  const [got, data, seconds] = await asked; const more = got === want ? await also(data) : false
  mark(name, more, `${got} ${seconds} s ${more ? '' : JSON.stringify(data).slice(0, 400)}`)
  return data
}

/** The server has her in this cell, and the answer told the same place. */
const stands = cell => async data => {
  const at = await place(); const gap = at ? Math.hypot(...at.map((n, i) => n - data.at[i])) : 99
  if (gap > 0.2) say('  the server has', at)
  return gap <= 0.2 && cell.every((n, i) => n === Math.floor(at[i] + (i === 1 ? 0.2 : 0)))
}

/** Is the count of this item in her bag the one of the server? `clear` with 0 counts and takes nothing. */
const has = async (name, count) => !!await ask(`clear ${NAME} ${name} 0`, count ? new RegExp(`Found ${count} matching`) : /No items were found/, 2000)

async function place_and_collect (visit, at) {
  const slot = (n, thing) => order(`item replace entity ${NAME} container.${n} with ${thing}`)
  order('fill -12 100 7 4 100 12 stone') // the part that was 4 lower
  order('kill @e[type=item]'); order(`clear ${NAME}`); slot(20, 'dirt 5'); order('setblock 0 101 7 barrel'); await at(0.5, 101, 5.5)
  await expect('place_that_the_server_refuses', visit.place(1, 101, 7, 'dirt'), 'refused not_placed', async () => await isBlock([1, 101, 7], 'air') && has('dirt', 5))
  order(`gamemode survival ${NAME}`); await sleep(500)
  await expect('place_on_a_barrel', visit.place(0, 102, 7, 'dirt'), 'ok', async () =>
    await isBlock([0, 102, 7], 'dirt') && await isBlock([0, 101, 7], 'barrel[open=false]') && has('dirt', 4))
  await expect('hand', visit.act('look'), 'ok', async data => data.hand === 'dirt' && data.bag.dirt === 4 &&
    !!await ask(`data get entity ${NAME} SelectedItem`, /entity data: .*minecraft:dirt/))
  order('summon armor_stand 2.5 101 5.5'); await sleep(500)
  await expect('place_in_an_entity', visit.place(2, 101, 5, 'dirt'), 'refused covered', () => isBlock([2, 101, 5], 'air'))
  order(`give ${NAME} snow_block 1`); await sleep(500)
  await expect('place_a_substitute', visit.place(1, 101, 7, 'snow_block'), 'refused ambiguous', () => isBlock([1, 101, 7], 'air'))
  const lies = (name, count, ...where) => order(`summon item ${where.join(' ')} {PickupDelay:40s,Item:{id:"minecraft:${name}",count:${count}}}`)
  order('kill @e[type=armor_stand]'); lies('coal', 3, 4.5, 101, 8.5); lies('dirt', 2, -2.5, 101, 8.5); lies('emerald', 1, 0.5, 101, -6.5); await sleep(500)
  await expect('collect', visit.act('collect'), 'ok', async data => data.gained.coal === 3 && data.gained.dirt === 2 && await has('coal', 3) && has('dirt', 6))
  await expect('collect_nothing', visit.act('collect'), 'refused nothing_near')
  order('setblock 3 100 9 lava'); order('setblock 5 100 11 lava'); lies('coal', 1, 4.5, 101, 10.5); await at(0.5, 101, 5.5)
  await expect('collect_beside_lava', visit.act('collect'), 'refused not_reached', data => data.left.includes('coal'))
  order('setblock 3 100 9 stone'); order('setblock 5 100 11 stone'); for (let n = 0; n < 36; n++) slot(n, 'stone 64')
  await sleep(1000); await expect('collect_with_a_full_bag', visit.act('collect'), 'refused full_bag', data => data.left.includes('coal'))
  slot(20, 'dirt 63'); order('kill @e[type=item]'); lies('dirt', 5, 4.5, 101, 8.5); await sleep(1000)
  const lying = async () => (await ask('execute as @e[type=item,limit=1] run data get entity @s Item.count', /entity data: (\d+)/))?.[1]
  await expect('collect_a_part', visit.act('collect'), 'partial full_bag', async data => data.gained.dirt === 1 && data.left.includes('dirt') && await lying() === '4')
  order(`clear ${NAME}`); order('kill @e[type=!player]'); await sleep(500)
}

/** A row, walls and floors on a clean part of the platform. The server tells what each cell has. */
async function build (visit, at) {
  const range = (a, b) => Array.from({ length: Math.abs(a - b) + 1 }, (_, i) => Math.min(a, b) + i)
  const all = async (from, to, name) => {
    for (const x of range(from[0], to[0])) for (const y of range(from[1], to[1])) for (const z of range(from[2], to[2])) if (!await isBlock([x, y, z], name)) return false
    return true
  }
  const scene = async (dirt, place, ...more) => { for (const text of ['fill -3 101 7 5 105 12 air', `clear ${NAME}`, `give ${NAME} dirt ${dirt}`, ...more]) order(text); await at(...place) }
  const counts = (placed, had, undone) => data => data.block === 'dirt' && data.placed === placed && data.had === had && data.undone === undone
  /** One request, and the cells that must be dirt after it. */
  const one = async (name, [from, to], want, told, rest, also = () => all(from, to, 'dirt')) =>
    await expect(name, visit.build(from, to, 'dirt'), want, async data => counts(...told)(data) && await has('dirt', rest) && also())
  const here = [0.5, 101, 7.5]; const row = [[2, 101, 9], [-1, 101, 9]]; const floor = [[-1, 101, 9], [1, 101, 11]]
  await scene(9, here); await one('build_a_row', row, 'ok', [4, 0, 0], 5)
  await scene(9, [0.5, 102, 7.5], 'setblock 0 101 7 stone'); await one('build_a_wall', [[-1, 101, 9], [1, 103, 9]], 'ok', [9, 0, 0], 0)
  await scene(4, here); await one('build_a_part_of_a_floor', floor, 'partial not_in_bag', [4, 0, 5], 0, () => all([-1, 101, 11], [1, 101, 11], 'dirt'))
  order(`give ${NAME} dirt 6`); await sleep(500); await one('build_goes_on', floor, 'ok', [5, 4, 0], 1); await one('build_that_is_done', floor, 'ok', [0, 9, 0], 1)
  await scene(9, here, 'setblock 0 101 9 stone')
  await one('build_around_a_block', row, 'partial not_free', [3, 0, 1], 6, async () => await isBlock([0, 101, 9], 'stone') && await all([-1, 101, 9], [-1, 101, 9], 'dirt') && all([1, 101, 9], row[0], 'dirt'))
  await scene(16, [0, 101, 7.5]); await one('build_16', [[-2, 101, 8], [1, 101, 11]], 'ok', [16, 0, 0], 0)
  order(`gamemode adventure ${NAME}`); await scene(4, here); await one('build_that_the_server_refuses', row, 'refused not_placed', [0, 0, 4], 4, () => all(...row, 'air'))
  order(`gamemode survival ${NAME}`); await scene(1, here); order(`clear ${NAME}`)
}

/** No item lies on the platform. A chicken far below it can lay an egg. */
const clean = async () => !!await ask('execute positioned 0.5 101 0.5 if entity @e[type=item,distance=..20]', /Test failed/, 2000)

async function craft (visit, at) {
  const bag = async (...things) => { order(`clear ${NAME}`); for (const thing of things) order(`give ${NAME} ${thing}`); await sleep(500) }
  const all = async (...pairs) => { for (const [name, count] of pairs) if (!await has(name, count)) return false; return await clean() }
  await at(0.5, 101, 5.5); await bag('oak_log 3')
  await expect('recipe', visit.act('recipe', { item: 'crafting_table', count: 1 }), 'ok', data => data.table === 'none' && Object.values(data.missing).join() === '4')
  await expect('craft_in_the_bag', visit.craft('oak_planks', 4), 'ok', data => data.gained.oak_planks === 4 && data.used.oak_log === 1 && all(['oak_log', 2], ['oak_planks', 4]))
  await expect('craft_a_table', visit.craft('crafting_table', 1), 'ok', () => all(['crafting_table', 1], ['oak_planks', 0], ['oak_log', 2]))
  await expect('craft_with_no_table', visit.craft('furnace', 1), 'refused missing', data => data.table === 'missing')
  await expect('place_a_table', visit.place(1, 101, 7, 'crafting_table'), 'ok', () => isBlock([1, 101, 7], 'crafting_table'))
  await expect('place_a_log_up', visit.place(2, 101, 7, 'oak_log'), 'ok', async data => data.axis === 'y' && await isBlock([2, 101, 7], 'oak_log[axis=y]') && has('oak_log', 1))
  order('setblock 3 103 7 stone'); await sleep(500)
  await expect('place_a_log_on_a_side', visit.place(2, 103, 7, 'oak_log'), 'ok', data => data.axis === 'x' && isBlock([2, 103, 7], 'oak_log[axis=x]'))
  await bag('cobblestone 20', 'dirt 1')
  await expect('craft_at_a_table', visit.craft('furnace', 2), 'ok', data => data.gained.furnace === 2 && data.used.cobblestone === 16 && all(['furnace', 2], ['cobblestone', 4], ['dirt', 1]))
  await bag('milk_bucket', 'milk_bucket', 'milk_bucket', 'sugar 2', 'egg', 'wheat 3')
  await expect('craft_that_leaves_buckets', visit.craft('cake', 1), 'ok', data => data.gained.bucket === 3 && all(['cake', 1], ['bucket', 3], ['milk_bucket', 0]))
  await bag('oak_planks 32')
  await expect('craft_64', visit.craft('stick', 64), 'ok', () => all(['stick', 64], ['oak_planks', 0]))
  await bag('cobblestone 512') // 768 clicks: the server does not kick her
  await expect('craft_64_at_a_table', visit.craft('furnace', 64, { deadline_ms: 60000 }), 'ok', () => all(['furnace', 64], ['cobblestone', 0]))
  await bag('netherite_upgrade_smithing_template', 'diamond 7', 'netherrack')
  await expect('craft_a_copy_of_an_ingredient', visit.craft('netherite_upgrade_smithing_template', 2), 'ok', data => !data.lost.length && all(['netherite_upgrade_smithing_template', 2], ['diamond', 0]))
  await bag('coal 2', 'stick 2'); order('gamerule limited_crafting true'); order(`recipe take ${NAME} *`); await sleep(500)
  await expect('craft_that_the_server_does_not_know', visit.craft('torch', 4), 'partial no_result', data => !data.lost.length && !data.gained.torch && all(['coal', 2], ['stick', 2], ['torch', 0]))
  order(`item replace entity ${NAME} weapon.offhand with coal 5`); await sleep(500)
  await expect('craft_gives_back_to_the_other_hand', visit.craft('torch', 4), 'partial no_result', data => !data.lost.length && data.bag.coal === 7 && all(['coal', 7], ['stick', 2]))
  order('gamerule limited_crafting false'); order(`clear ${NAME}`)
  for (let n = 0; n < 36; n++) order(`item replace entity ${NAME} container.${n} with ${n === 20 ? 'oak_log 2' : 'stone 64'}`)
  await sleep(500)
  await expect('craft_with_a_full_bag', visit.craft('oak_planks', 4), 'partial full_bag', data => !data.lost.length && all(['oak_log', 2], ['oak_planks', 0]))
  order(`item replace entity ${NAME} container.21 with oak_planks[custom_name="x"] 1`); await sleep(500)
  await expect('craft_beside_a_stack_with_a_name', visit.craft('oak_planks', 4), 'partial full_bag', data => !data.lost.length && all(['oak_log', 2], ['oak_planks', 1]))
  await bag(); order('kill @e[type=item]'); await at(0.5, 101, -5.5); await bag('cobblestone 8')
  await expect('craft_far_from_the_table', visit.craft('furnace', 1), 'refused no_table', () => all(['cobblestone', 8]))
  await bag()
}

/** One visit with the client of the bot: she crafts from the planks of the last check. The bot can also read each answer of this run. */
async function client () {
  let text = ''
  const bot = spawn('python3', [join(here, 'try_client.py'), join(temp, 'body.sock'), join(temp, 'answers.jsonl')], { stdio: ['ignore', 'pipe', 'inherit'] })
  bot.stdout.on('data', data => { text += data })
  const code = await new Promise(resolve => bot.once('close', resolve))
  const { steps, answers, bad } = code === 0 ? JSON.parse(text) : {}
  mark('the_client_of_the_bot', steps?.join() === ['ok  Place', 'ok  Look', 'ok  Place', 'ok  Crafted', 'refused bad_count NoneType', 'ok  NoneType'].join(), steps)
  mark('the_bot_reads_each_answer', answers > 50 && bad.length === 0, `${answers} answers ${JSON.stringify(bad ?? []).slice(0, 1500)}`)
}

/** A visit of `nami_cli.py`, as its JSON. */
async function command (...more) {
  let text = ''
  const bot = spawn('python3', [join(here, '../../tests/eval/nami_cli.py'), 'visit', '--json', '--body', join(temp, 'body.sock'), '--generation', 'trial', ...more],
    { stdio: ['ignore', 'pipe', 'inherit'] })
  bot.stdout.on('data', data => { text += data })
  const code = await new Promise(resolve => bot.once('close', resolve)); all += text
  if (code !== 0) say('  ', text)
  return code === 0 ? JSON.parse(text) : { steps: [] }
}

/** One visit from the command line, with calls as a model makes them. The server then tells if each effect is true. */
async function hands () {
  await sleep(THROTTLE); let visit = new Visit(); await expect('hands_scene', visit.ask('open'), 'ok')
  order(`gamemode survival ${NAME}`); order(`clear ${NAME}`); order(`give ${NAME} oak_log 3`); order('kill @e[type=item]')
  order('fill -3 101 3 5 102 6 air'); order('setblock 3 101 5 dirt'); order(`tp ${NAME} 0.5 101 5.5 0 0`); await sleep(1500)
  await expect('hands_scene_is_there', visit.act('look'), 'ok', data => data.cell.join() === '0,101,5' && data.bag.oak_log === 3 && isBlock([3, 101, 5], 'dirt'))
  await visit.ask('close'); await sleep(THROTTLE)

  const calls = ['look', 'dig:{"x":3,"y":101,"z":5,"block":"dirt"}', 'collect', 'walk:{"x":0,"y":101,"z":5}', 'place:{"x":2,"y":101,"z":5,"block":"dirt"}',
    'craft:{"item":"oak_planks","count":8}', 'build:{"x":-1,"y":101,"z":7,"to_x":1,"to_y":101,"to_z":7,"block":"oak_planks"}', 'dig:{"x":2,"y":101,"z":5,"block":"stone"}', 'recipe:{"item":"furnace","count":1}', 'walk:{"x":"2","y":101,"z":3}']
  const told = await command(...calls)
  say('  ', told.entered); for (const { action, result } of told.steps) say('  ', `${action}: ${result}`)
  const starts = told.steps.map(({ result }) => result.split(/[.:]/)[0]); say('  ', JSON.stringify(told.effects))
  mark('hands_texts', starts.join() === [...Array(7).fill('Done'), 'Not done', 'Done', 'Not done'].join() && !told.over, starts.join())
  mark('hands_effects', JSON.stringify(told.effects) === JSON.stringify({
    dug: { dirt: 1 }, placed: { dirt: 1, oak_planks: 3 }, built: [3], gained: { dirt: 1 }, used: { oak_log: 2 }, crafted: { oak_planks: 8 }, walked: [[0, 101, 5]]
  }))

  await sleep(THROTTLE); visit = new Visit()
  await expect('hands_effects_are_true', visit.ask('open'), 'ok', async data => await stands([0, 101, 5])(data) && await isBlock([3, 101, 5], 'air') &&
    await isBlock([2, 101, 5], 'dirt') && await isBlock([-1, 101, 7], 'oak_planks') && await isBlock([0, 101, 7], 'oak_planks') && await isBlock([1, 101, 7], 'oak_planks') &&
    await has('dirt', 0) && await has('oak_log', 1) && has('oak_planks', 5))
  await visit.ask('close')
}

/** One whole visit after `hands`, with its prompt, a fake model and its note. */
async function whole () {
  await sleep(THROTTLE); const did = '我挖了一块泥土，又做成了四根木棍。'
  const told = await command('--model', '--note', JSON.stringify({ did }), 'dig:{"x":2,"y":101,"z":5,"block":"dirt"}', 'collect', 'craft:{"item":"stick","count":4}')
  const left = !await online()
  for (const { action, result } of told.steps) say('  ', `${action}: ${result}`)
  say('  ', JSON.stringify(told.effects), JSON.stringify(told.note), told.seconds, 's')
  mark('whole_visit', left && told.end === 'stopped' && told.model_requests === 5 && told.prompt.includes('oak_planks') && told.note.did === did, told.end)
  mark('whole_visit_effects', JSON.stringify(told.effects) === JSON.stringify({
    dug: { dirt: 1 }, placed: {}, built: [], gained: { dirt: 1 }, used: { oak_planks: 2 }, crafted: { stick: 4 }, walked: []
  }) && await isBlock([2, 101, 5], 'air'))
}

async function main () {
  await expect('no_server', new Visit().ask('open'), 'refused no_server')
  server = spawn(java, ['-Xms1G', '-Xmx2G', '-jar', jar, 'nogui'], { cwd: folder, stdio: ['pipe', 'pipe', 'ignore'] })
  server.stdin.on('error', () => {}); server.stdout.on('data', data => { out += data }); server.on('error', () => {})
  for (let i = 0; i < 360 && server.exitCode === null && !out.includes('Done ('); i++) await sleep(500)
  mark('server_start', out.includes('Done (') && /ViaVersion/.test(out) && /ViaBackwards/.test(out)); if (!results.server_start) return
  for (const rule of ['whitelist off', 'gamerule spawn_mobs false', 'time set noon']) order(rule)

  let visit = new Visit()
  await expect('open', visit.ask('open'), 'ok', data => data.health > 0 && data.food > 0 && data.time !== null)
  if (!results.open) return
  const tasks = `/proc/${supervisor.pid}/task` // the supervisor starts the body in a thread
  const body = readdirSync(tasks).map(task => readFileSync(`${tasks}/${task}/children`, 'utf8').trim()).find(Boolean)
  // A floor at y=100, a wall of 1 block, one part 3 lower, one part 4 lower.
  for (const text of [`gamemode survival ${NAME}`, `clear ${NAME}`, 'fill -12 96 -12 12 100 12 stone', 'fill -12 101 -12 12 107 12 air',
    'fill 7 98 -12 12 100 12 air', 'fill -12 97 7 4 100 12 air', 'fill -4 101 -12 -4 101 6 stone', 'setblock 2 101 0 oak_fence',
    'setblock 0 101 -2 dirt', 'setblock 1 101 -2 snow_bricks', 'setblock -1 101 -2 snow_block',
    `setblock -2 101 -2 oak_sign{front_text:{messages:["${SECRET}","","",""]}}`, `tp ${NAME} 0.5 101 0.5 0 0`, `say ${SECRET}`]) order(text)
  await sleep(3000)

  await expect('look', visit.act('look'), 'ok', data => {
    const seen = Object.fromEntries(data.blocks.map(b => [b.name, b]))
    return seen.dirt?.sure === true && seen.snow_block?.sure === false && seen.oak_sign && !seen.snow_bricks
  })
  await expect('dig', visit.dig(0, 101, -2, 'dirt'), 'ok', () => isBlock([0, 101, -2], 'air'))
  await expect('dig_a_substitute', visit.dig(1, 101, -2, 'snow_block'), 'refused ambiguous', () => isBlock([1, 101, -2], 'snow_bricks'))
  await expect('dig_another_block', visit.dig(2, 101, 0, 'dirt'), 'refused other_block')
  await expect('dig_a_part_of_a_building', visit.dig(2, 101, 0, 'oak_fence'), 'refused kept', () => isBlock([2, 101, 0], 'oak_fence'))
  await expect('dig_what_she_cannot_see', visit.dig(2, 99, 0, 'dirt'), 'refused not_in_sight', data => !data.now)
  await expect('walk_around_a_fence', visit.walk(4, 101, 0), 'ok', stands([4, 101, 0]))
  await expect('walk_up_1', visit.walk(-4, 102, 2), 'ok', stands([-4, 102, 2]))
  await expect('walk_to_the_edge', visit.walk(5, 101, 0), 'ok', stands([5, 101, 0]))
  await expect('walk_down_3', visit.walk(10, 98, 0), 'ok', stands([10, 98, 0]))
  await expect('walk_up_3', visit.walk(8, 98, 0), 'ok', stands([8, 98, 0]))
  order(`tp ${NAME} 0.5 101 5.5 0 0`); await sleep(1500)
  await expect('walk_down_4', visit.walk(0, 97, 10), 'refused no_way', async () => (await place())[1] === 101)
  const at = async (...place) => { order(`tp ${NAME} ${place.join(' ')} 0 0`); await sleep(1500) }
  // Lava in a hole of the floor, blue ice up to the edge of the part that is 3 lower, and a shaft under half of her box.
  for (const text of ['setblock 3 100 4 lava', 'fill 1 100 -6 6 100 -6 blue_ice', 'fill 0 96 -8 0 100 -8 air']) order(text)
  await sleep(1000)
  await expect('walk_beside_lava', visit.walk(3, 101, 3), 'refused not_safe')
  await expect('walk_on_ice_to_an_edge', visit.walk(6, 101, -6), 'refused no_floor')
  await at(0.8, 101, -7.5)
  await expect('dig_the_block_that_holds_her', visit.dig(1, 100, -8, 'stone'), 'refused under_her', () => isBlock([1, 100, -8], 'stone'))
  await expect('walk_from_the_edge_of_a_block', visit.walk(-2, 101, -8), 'ok', stands([-2, 101, -8]))
  await at(-2.5, 101, -9.5)
  const pushed = visit.walk(5, 101, -10); await sleep(700); order(`execute as ${NAME} at @s run tp @s ~ ~ ~-1`)
  await expect('push_in_a_walk', pushed, 'partial way_changed', data => stands(data.cell)(data))
  for (const text of ['setblock 3 100 4 stone', 'fill 0 96 -8 0 100 -8 stone']) order(text)
  await at(0.5, 101, 5.5)
  order(`gamemode adventure ${NAME}`); order('setblock 0 101 4 dirt'); await sleep(1000)
  await expect('dig_that_the_server_refuses', visit.dig(0, 101, 4, 'dirt'), 'refused not_broken', () => isBlock([0, 101, 4], 'dirt'))
  await place_and_collect(visit, at)
  await craft(visit, at)
  await build(visit, at)
  mark('second_stream', (await new Visit().ask('open'))[0] === 'refused busy')
  const memory = readFileSync(`/proc/${body}/status`, 'utf8').match(/VmHWM:\s+(\d+)/); say('  most memory of the body:', Math.round(memory[1] / 1024), 'MB (the default limit of the supervisor is 256)')
  await expect('close', visit.ask('close'), 'ok', async () => !await online())

  /** A new visit with an action that takes long, and an end in its middle: she leaves, and nothing goes on. */
  const cut = async (name, begin, end, want) => {
    await sleep(THROTTLE); visit = new Visit(); await expect(`${name}_open`, visit.ask('open'), 'ok')
    order(`tp ${NAME} 0.5 101 0.5 0 0`); order('setblock 0 101 -2 obsidian'); order('setblock 0 101 2 stone'); await sleep(1500)
    const from = out.length; const asked = begin(); await sleep(1000); await end()
    const at = performance.now(); let left = false
    while (!left && performance.now() - at < 3500) { left = out.slice(from).includes(`${NAME} left the game`); await sleep(20) }
    const seconds = (performance.now() - at) / 1000; const [got] = await asked
    mark(name, left && seconds < 3 && (want === null || got === want) && await isBlock([0, 101, 2], 'stone'), `${got}, left after ${seconds.toFixed(1)} s`)
  }
  await cut('end_of_the_stream_in_a_walk', () => visit.walk(0, 101, -10), () => visit.socket.destroy(), null)
  await cut('kick_in_a_dig', () => visit.dig(0, 101, 2, 'stone'), () => order(`kick ${NAME} ${SECRET}`), 'unknown kicked')
  await cut('deadline_in_a_walk', () => visit.walk(0, 101, -10, { deadline_ms: 1400 }), () => {}, 'unknown deadline')

  // Items are in the crafting field when the visit ends. She closes the window, so nothing falls.
  const sticks = async () => { order(`clear ${NAME}`); order(`give ${NAME} oak_planks 64`); await sleep(400); return await visit.craft('stick', 64) }
  await cut('end_of_the_stream_in_a_craft', sticks, () => visit.socket.destroy(), null)
  mark('nothing_falls_at_the_end', await clean())

  order('whitelist on'); await sleep(THROTTLE)
  await expect('not_on_the_list', new Visit().ask('open'), 'refused not_allowed')
  order('whitelist off'); await sleep(THROTTLE)
  await client(); await hands(); await whole()
  mark('no_words_of_players', all.length > 0 && !all.includes(SECRET))
}

const supervisor = spawn('python3', [join(here, 'supervisor.py'), join(temp, 'config.json')], { stdio: ['ignore', 'ignore', 'pipe'] })
supervisor.stderr.on('data', data => { for (const line of data.toString().trim().split('\n')) say('  ', line) })
const cap = setTimeout(() => { say('RESULT FAIL time cap'); server?.kill('SIGKILL'); supervisor.kill('SIGTERM'); process.exit(4) }, 8 * 60000)
try { await sleep(1000); await main() } catch (error) { mark('script', false, String(error.stack).slice(0, 600)) }
const ended = new Promise(resolve => supervisor.once('exit', resolve))
supervisor.kill('SIGTERM'); await Promise.race([ended, sleep(5000)])
mark('supervisor_ends', supervisor.exitCode === 0)
if (server) {
  const gone = new Promise(resolve => server.once('exit', resolve))
  if (server.exitCode === null) { order('stop'); await Promise.race([gone, sleep(40000)]); server.kill('SIGKILL') }
}
clearTimeout(cap); rmSync(temp, { recursive: true, force: true })
const bad = Object.keys(results).filter(name => !results[name])
say('RESULT', bad.length ? 'FAIL' : 'PASS', `${Object.keys(results).length - bad.length} of ${Object.keys(results).length}`, bad.join(' '))
process.exit(bad.length ? 1 : 0)
