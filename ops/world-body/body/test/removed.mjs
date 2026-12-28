// Each new guard of actions.mjs is removed alone, in a copy of the folder. It prints the tests that fail.
import { spawn } from 'node:child_process'
import { cpSync, mkdtempSync, readFileSync, symlinkSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'

const M = {
  'the code before': [readFileSync(join(import.meta.dirname, '../actions.mjs'), 'utf8'), readFileSync(join(import.meta.dirname, 'before.mjs'), 'utf8')]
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
  console.log(`${rc ? 'fails' : 'PASSES'} rc=${rc} | ${name} | ${bad.join('; ')} | ${why.join(' ## ')}`)
}
const all = Object.entries(M); await Promise.all(Array.from({ length: 4 }, async () => { while (all.length) await run(all.shift()) }))
