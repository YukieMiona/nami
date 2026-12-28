// Each new guard of actions.mjs is removed alone, in a copy of the folder. It prints the tests that fail.
import { spawn } from 'node:child_process'
import { cpSync, mkdtempSync, readFileSync, symlinkSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'

const M = {
  'none (control)': ['', ''],
  'collect: 8 blocks': ['far(at, from) <= NEAR && ', ''],
  'collect: sight': [' && view.sees(cell, [aim]))\n    .sort', ')\n    .sort'],
  'collect: cells beside the item': ['[[x, y, z], ...beside]', '[[x, y, z]]'],
  'collect: safe cell before a walk': ['if (view.floor(...cell) === null || !view.safeCell(...cell)) continue', ''],
  'collect: wait for the pick-up': ["if (status === 'ok') await until(() => !bot.entities[id], PICKUP_MS, signal)", ''],
  'collect: stop after a change': ["{ why = reason; break }", '{ why = reason }'],
  'collect: unknown walk': ["if (status === 'unknown') return [status, reason, {}]", ''],
  'collect: room in the bag': ['if (room(next.item)) {', 'if (true) {'],
  'collect: full bag told': ["if (!room(next.item)) why = 'full_bag'", ''],
  'collect: number of items': ['tried.size >= ITEMS || ', ''],
  'collect: no time left': [' || most < 1', ''],
  'collect: length of a way': ["if (way.length > most) return ['refused', 'too_long', {}]", ''],
  'collect: too long is a limit': ["if (reason === 'too_long') why = 'limit'", ''],
  'collect: bag after the pick-up': ["if (!await until(() => !owed, CONFIRM_MS, signal)) return ['unknown', 'no_confirmation', {}]", ''],
  'collect: an orb is no item': [" && bot.entities[what]?.name === 'item'", ''],
  'collect: 40 names': ["data.left = Object.fromEntries(Object.entries(counts(rest)).slice(0, VIEW.kinds))", 'data.left = counts(rest)'],
  'collect: items left': ['if (more.length && !rest.length)', 'if (more.length)'],
  'collect: nothing near': ["if (!seen.size) return ['refused', 'nothing_near', {}]", ''],
  'collect: refused with no step': ["more.length || far(from, data.at) > 0.3 ? 'partial' : 'refused'", "'partial'"],
  'place: substitute': ["if (SUBSTITUTES.has(name)) return ['refused', 'ambiguous', {}]\n  if (!plain", 'if (!plain'],
  'place: one state': ['kind.minStateId === kind.maxStateId && ', ''],
  'place: full shape of the block': ['full(kind) && ', ''],
  'place: falls': ['!FALLS.test(name) && ', ''],
  'place: changes more': [' && !NOT_PLACED.has(name)', ''],
  'place: own names only': ['Object.hasOwn(all, name) ? all[name] : null', 'all[name]'],
  'place: in the bag': ["if (!items.length) return ['refused', 'not_in_bag', {}]", ''],
  'place: look before the hand': ['if (first.refusal) return first.refusal', ''],
  'place: look after the hand': ['const { refusal, base, side, aim, was } = spot(bot, cell)', 'const { refusal, base, side, aim, was } = first'],
  'place: time': ["if (left() < 2 * CONFIRM_MS + 1000) return ['refused', 'too_slow', {}]", ''],
  'place: loaded': ["if (!block) return no('not_loaded')", ''],
  'place: air only': ["if (!AIR.has(block.name)) return", "if (block.shapes.length) return"],
  'place: reach': ["if (near(eye, cell) > REACH) return no('too_far')", ''],
  'place: sight': ["if (!view.sees(cell)) return no('not_in_sight')", ''],
  'place: her box': ['[bot.entity, ...Object.values(bot.entities)]', 'Object.values(bot.entities).filter(e => e !== bot.entity)'],
  'place: entities': ['[bot.entity, ...Object.values(bot.entities)]', '[bot.entity]'],
  'place: painting': ['const hangs = HANGS[name]', 'const hangs = undefined'],
  'place: cactus': ["if (beside.some(([, other]) => other?.name === 'cactus')) return no('not_safe')", ''],
  'place: full neighbour': ['if (!base || !full(base)) continue', 'if (!base?.shapes.length) continue'],
  'place: side in reach': ['return far(eye, to) <= REACH && ', 'return '],
  'place: side in sight': [' && view.sees(cell, [aim])\n', '\n'],
  'place: hand confirmed': ["if (!await hold(bot, item, signal)) return ['unknown', 'no_confirmation', {}]", 'await hold(bot, item, signal)'],
  'place: name in the hand': ["if (heldItem?.name !== name) return ['refused', 'not_in_hand', {}]", "if (!heldItem) return ['ok', '', {}]"],
  'place: item in the hand first': ['items.find(item => item === bot.heldItem) ?? items.at(-1)', 'items.at(-1)'],
  'place: slots of the hand first': ['items.at(-1)', 'items[0]'],
  'place: free slot first': ['bot.inventory.firstEmptyHotbarSlot() ?? ', ''],
  'place: sneak': ["bot.setControlState('sneak', true)\n    const", 'const'],
  'place: number of the click': ['if (sequenceId >= mine) handled = true', 'handled = true'],
  'place: block was sent': ["if (sent === name && paid) return ['ok'", "if (paid) return ['ok'"],
  'place: hand was used': ["if (sent === name && paid) return ['ok'", "if (sent === name) return ['ok'"],
  'place: not placed and used': ['handled && !paid && sent', 'handled && sent'],
  'place: not placed needs an answer': ['return handled && !paid', 'return !paid'],
  'place: wait for her hand': ['sent === name ? paid : handled', 'sent === name || handled'],
  'place: slot of the hand': ['at === slot && ', ''],
  'place: sneak ends': ['bot.clearControlStates(); unwatch()\n    client', 'unwatch()\n    client']
}
const home = resolve(import.meta.dirname, '..'); const code = readFileSync(join(home, 'actions.mjs'), 'utf8')
const run = async ([name, pairs]) => {
  const at = mkdtempSync(join(tmpdir(), 'removed-')); let text = code
  for (let i = 0; i < pairs.length; i += 2) {
    if (!text.includes(pairs[i])) { console.log('BAD', name, 'no such text'); return }
    text = text.replace(pairs[i], () => pairs[i + 1])
  }
  cpSync(home, at, { recursive: true, filter: from => !from.includes('node_modules') }); symlinkSync(join(home, 'node_modules'), join(at, 'node_modules'))
  writeFileSync(join(at, 'actions.mjs'), text)
  const child = spawn(process.execPath, ['--test', '--test-force-exit', '--test-reporter=tap', '--test-name-pattern=collect|place|click|transcript|each end', 'test/session.test.mjs'], { cwd: at })
  let out = ''; child.stdout.on('data', data => { out += data })
  const rc = await new Promise(resolve => child.on('exit', resolve))
  const bad = [...out.matchAll(/^not ok \d+ - (.*)$/gm)].map(m => m[1])
  const why = [...out.matchAll(/^ +error: (?:\|-\n)?([\s\S]*?)\n +code:/gm)].map(m => m[1].replace(/\s+/g, ' ').trim().slice(0, 160))
  console.log(`${rc ? 'fails' : 'PASSES'} rc=${rc} | ${name} | ${bad.join('; ')} | ${why[0] ?? ''}`)
}
const all = Object.entries(M); await Promise.all(Array.from({ length: 4 }, async () => { while (all.length) await run(all.shift()) }))
