// The real program with the real library, and no game server: how it starts and how it ends. It needs `npm ci`.
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import net from 'node:net'
import { tmpdir } from 'node:os'
import { join, relative } from 'node:path'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'

import data from 'minecraft-data'
import library from 'minecraft-protocol'

const OPEN = { v: 1, op: 'open', generation: 'g1', session: 's1', visit: 'v1', seq: 0, deadline_ms: 8000 }

/** Start the program for a port. `line` is its first line, '' when it ends with none. */
async function run (port, frame, during, more = { username: 'NamiTest' }) {
  const folder = mkdtempSync(join(tmpdir(), 'body-')); const config = join(folder, 'config.json')
  writeFileSync(config, JSON.stringify({ port, ...more }))
  const body = spawn(process.execPath, [fileURLToPath(new URL('../body.mjs', import.meta.url)), config], { stdio: ['pipe', 'pipe', 'pipe'] })
  try {
    let out = ''; let log = ''; body.stdout.on('data', data => { out += data }); body.stderr.on('data', data => { log += data })
    const exit = once(body, 'exit')
    body.stdin.on('error', () => {}) // it can end before it reads
    body.stdin.write(JSON.stringify(frame) + '\n')
    await during?.(body)
    const begin = performance.now(); const [code] = await exit
    return { out, log, code, seconds: (performance.now() - begin) / 1000 }
  } finally { body.kill('SIGKILL'); rmSync(folder, { recursive: true }) }
}

const said = out => { const lines = out.trim().split('\n'); assert.equal(lines.length, 1, out); const { status, reason } = JSON.parse(lines[0]); return [status, reason] }

async function listen (server) { server.listen(0, '127.0.0.1'); await once(server, 'listening'); return server.address().port }

test('no server', async () => {
  const server = net.createServer(); const port = await listen(server); server.close(); await once(server, 'close')
  const got = await run(port, OPEN)
  assert.deepEqual([...said(got.out), got.code], ['refused', 'no_server', 0])
})

test('a server that says nothing, until the deadline, SIGTERM and the end of stdin', async () => {
  const sockets = []; const server = net.createServer(socket => { sockets.push(socket); socket.on('error', () => {}) }); const port = await listen(server)
  try {
    const got = await run(port, { ...OPEN, deadline_ms: 4000 })
    assert.deepEqual([...said(got.out), got.code], ['refused', 'no_answer', 0])
    for (const end of [body => body.kill('SIGTERM'), body => body.stdin.end()]) {
      const joined = once(server, 'connection')
      const cut = await run(port, OPEN, async body => { await joined; end(body) })
      assert.deepEqual([cut.out, cut.code], ['', 0]); assert.ok(cut.seconds < 3, `${cut.seconds} seconds`)
    }
  } finally { for (const socket of sockets) socket.destroy(); server.close() }
})

test('a server that is full', async () => {
  const server = library.createServer({ 'online-mode': false, host: '127.0.0.1', port: 0, version: '26.1', beforeLogin: client => client.end('The server is full!') })
  await once(server, 'listening')
  try {
    const got = await run(server.socketServer.address().port, OPEN)
    assert.deepEqual([...said(got.out), got.code], ['refused', 'full', 0])
  } finally { server.close() }
})

test('an error in the library ends the visit with no word of the server', async () => {
  const words = 'words of a player {{{'
  const server = library.createServer({ 'online-mode': false, host: '127.0.0.1', port: 0, version: '26.1' })
  server.on('playerJoin', client => {
    client.write('login', data('26.1').loginPacket)
    const properties = [{ key: 'textures', name: 'textures', value: Buffer.from(words).toString('base64') }]
    client.write('player_info', { action: { add_player: true }, data: [{ uuid: '11111111-1111-1111-1111-111111111111', player: { name: 'x', properties } }] })
  })
  await once(server, 'listening')
  try {
    const got = await run(server.socketServer.address().port, OPEN)
    assert.deepEqual([...said(got.out), got.code, got.log], ['refused', 'body_error', 0, ''])
  } finally { server.close() }
})

test('a wrong config starts nothing', async () => {
  const folder = mkdtempSync(join(tmpdir(), 'keep-')); const username = 'NamiTest'; const keep = join(folder, 'keep.json')
  try {
    for (const [port, more, cells] of [['25565', undefined], [25565, {}], [25565, { username: 12345 }], [25565, { username, keep: relative(process.cwd(), keep) }, '[]'], [25565, { username, keep: null }], [25565, { username, keep: '' }], [25565, { username, keep: join(folder, 'none') }],
      ...['{}', '[[1, 2]]', '[[1, 2, 3.5]]', '[["1", 2, 3]]', '[1]', 'x'].map(cells => [25565, { username, keep }, cells])]) {
      if (cells) writeFileSync(keep, cells)
      const got = await run(port, OPEN, undefined, more)
      assert.notEqual(got.code, 0, cells); assert.equal(got.out, '', cells)
    }
    const server = net.createServer(); const port = await listen(server); server.close(); await once(server, 'close')
    writeFileSync(keep, '[[1, -2, 3]]'); assert.deepEqual(said((await run(port, OPEN, undefined, { username, keep })).out), ['refused', 'no_server'])
  } finally { rmSync(folder, { recursive: true }) }
})
