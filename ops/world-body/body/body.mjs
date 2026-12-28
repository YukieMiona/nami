// The body of her world: `node body.mjs CONFIG.json`, started by ../supervisor.py (../README.md). It connects to one
// server and has no listener. It writes no file and no log.
import { readFileSync } from 'node:fs'
import net from 'node:net'
import { Session } from './session.mjs'
import { VERSION } from './substitutes.mjs'

const { host = '127.0.0.1', port, username, ...rest } = JSON.parse(readFileSync(process.argv[2], 'utf8'))
if (typeof host !== 'string' || !host || !Number.isInteger(port) || port < 1 || port > 65535 ||
    typeof username !== 'string' || !/^[A-Za-z0-9_]{3,16}$/.test(username) || Object.keys(rest).length) {
  throw new Error('config: host, port or username is wrong, or a key is not known')
}

// Only frames go to stdout. The library writes some errors with `console`, and they can have text of the server.
for (const name of ['log', 'info', 'warn', 'error', 'debug', 'trace']) console[name] = () => {}
const { default: mineflayer } = await import('mineflayer')

const session = new Session({
  input: process.stdin,
  output: process.stdout,
  begin: 0, // the start of the process: the time of the supervisor runs from there
  exit: code => process.exit(code),
  connect: () => mineflayer.createBot({
    host, port, username, version: VERSION, auth: 'offline', respawn: false, viewDistance: 4, logErrors: false, hideErrors: true,
    connect: client => client.setSocket(net.connect(port, host)) // the library can go to another host of a DNS record
  })
})
// An error that nobody caught can have text of the server, so it ends the visit with no word of it.
process.on('uncaughtException', () => session.over.abort('body_error'))
for (const signal of ['SIGTERM', 'SIGINT']) process.on(signal, () => session.leave())
session.start()
