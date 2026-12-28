// The real program with the real library, and no game server: how it starts and how it ends. It needs `npm ci`.
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import net from 'node:net'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'

const library = await import('minecraft-protocol').then(m => m.default, () => null)
const skip = library ? false : 'the packages are not installed'
const OPEN = { v: 1, op: 'open', generation: 'g1', session: 's1', visit: 'v1', seq: 0, deadline_ms: 8000 }

/** Start the program for a port. `line` is its first line, '' when it ends with none. */
async function run (port, frame, during) {
  const folder = mkdtempSync(join(tmpdir(), 'body-')); const config = join(folder, 'config.json')
  writeFileSync(config, JSON.stringify({ port, username: 'NamiTest' }))
  const body = spawn(process.execPath, [fileURLToPath(new URL('../body.mjs', import.meta.url)), config], { stdio: ['pipe', 'pipe', 'inherit'] })
  try {
    let out = ''; body.stdout.on('data', data => { out += data })
    const exit = once(body, 'exit')
    if (frame) body.stdin.write(JSON.stringify(frame) + '\n')
    await during?.(body)
    const begin = performance.now(); const [code] = await exit
    return { out, code, seconds: (performance.now() - begin) / 1000 }
  } finally { body.kill('SIGKILL'); rmSync(folder, { recursive: true }) }
}

const said = out => { const lines = out.trim().split('\n'); assert.equal(lines.length, 1, out); const { status, reason } = JSON.parse(lines[0]); return [status, reason] }

async function listen (server) { server.listen(0, '127.0.0.1'); await once(server, 'listening'); return server.address().port }

test('no server', { skip }, async () => {
  const server = net.createServer(); const port = await listen(server); server.close(); await once(server, 'close')
  const got = await run(port, OPEN)
  assert.deepEqual([...said(got.out), got.code], ['refused', 'no_server', 0])
})

test('a server that says nothing, until the deadline, SIGTERM and the end of stdin', { skip }, async () => {
  const sockets = []; const server = net.createServer(socket => { sockets.push(socket); socket.on('error', () => {}) }); const port = await listen(server)
  try {
    const got = await run(port, { ...OPEN, deadline_ms: 4000 })
    assert.deepEqual([...said(got.out), got.code], ['refused', 'no_answer', 0])
    for (const end of [body => body.kill('SIGTERM'), body => body.stdin.end()]) {
      const joined = once(server, 'connection')
      const cut = await run(port, OPEN, async body => { await joined; end(body) })
      assert.deepEqual([cut.out, cut.code], ['', 0]); assert.ok(cut.seconds < 1, `${cut.seconds} seconds`)
    }
  } finally { for (const socket of sockets) socket.destroy(); server.close() }
})

test('a server that is full', { skip }, async () => {
  const server = library.createServer({ 'online-mode': false, host: '127.0.0.1', port: 0, version: '26.1', beforeLogin: client => client.end('The server is full!') })
  await once(server, 'listening')
  try {
    const got = await run(server.socketServer.address().port, OPEN)
    assert.deepEqual([...said(got.out), got.code], ['refused', 'full', 0])
  } finally { server.close() }
})

test('a wrong config starts nothing', { skip }, async () => {
  const got = await run('25565', null)
  assert.notEqual(got.code, 0); assert.equal(got.out, '')
})
