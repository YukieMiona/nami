// The body of her world: `node body.mjs CONFIG.json`, started by ../supervisor.py (../README.md). It connects to one
// server and has no listener. It writes no file and no log.
import { readFileSync } from 'node:fs'
import net from 'node:net'
import { isAbsolute } from 'node:path'
import { Session } from './session.mjs'
import { VERSION } from './substitutes.mjs'

const { host = '127.0.0.1', port, username, keep, ...rest } = JSON.parse(readFileSync(process.argv[2], 'utf8'))
if (typeof host !== 'string' || !host || !Number.isInteger(port) || port < 1 || port > 65535 ||
    typeof username !== 'string' || !/^[A-Za-z0-9_]{3,16}$/.test(username) || Object.keys(rest).length) {
  throw new Error('config: host, port or username is wrong, or a key is not known')
}

// The cells of the buildings, [x, y, z] each. A wrong list must not start a body that can take a house down.
const cells = keep === undefined ? [] : typeof keep === 'string' && isAbsolute(keep) ? JSON.parse(readFileSync(keep, 'utf8')) : null
if (!Array.isArray(cells) || !cells.every(cell => Array.isArray(cell) && cell.length === 3 && cell.every(Number.isSafeInteger))) {
  throw new Error('config: keep is not the absolute path of a list of cells')
}
const kept = new Set(cells.map(cell => cell.join()))

// Only frames go to stdout. The library writes some errors with `console`, and they can have text of the server.
for (const name of ['log', 'info', 'warn', 'error', 'debug', 'trace']) console[name] = () => {}
const { default: mineflayer } = await import('mineflayer')

const session = new Session({
  input: process.stdin,
  output: process.stdout,
  begin: 0, // the start of the process: the time of the supervisor runs from there
  exit: code => process.exit(code),
  connect: () => Object.assign(mineflayer.createBot({
    host, port, username, version: VERSION, auth: 'offline', respawn: false, viewDistance: 4, logErrors: false, hideErrors: true,
    connect: client => client.setSocket(net.connect(port, host)) // the library can go to another host of a DNS record
  }), { kept })
})
// An error that nobody caught can have text of the server, so it ends the visit with no word of it.
process.on('uncaughtException', () => session.over.abort('body_error'))
for (const signal of ['SIGTERM', 'SIGINT']) process.on(signal, () => session.leave())
session.start()
