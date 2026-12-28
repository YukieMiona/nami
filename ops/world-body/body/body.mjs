// The body of her world: `node body.mjs CONFIG.json`, started by ../supervisor.py (../README.md). It connects to one
// server and has no listener. It writes no file and no log.
import { readFileSync } from 'node:fs'
import { Session } from './session.mjs'
import { VERSION } from './substitutes.mjs'

const { host = '127.0.0.1', port, username, ...rest } = JSON.parse(readFileSync(process.argv[2], 'utf8'))
if (typeof host !== 'string' || !host || !Number.isInteger(port) || port < 1 || port > 65535 ||
    !/^[A-Za-z0-9_]{3,16}$/.test(username) || Object.keys(rest).length) {
  throw new Error('config: host, port or username is wrong, or a key is not known')
}

// Only frames go to stdout. The library writes some errors with `console`, and they can have text of the server.
for (const name of ['log', 'info', 'warn', 'error', 'debug', 'trace']) console[name] = () => {}
const { default: mineflayer } = await import('mineflayer')

const session = new Session({
  input: process.stdin,
  output: process.stdout,
  exit: code => process.exit(code),
  connect: () => mineflayer.createBot({
    host, port, username, version: VERSION, auth: 'offline', respawn: false, viewDistance: 4, logErrors: false, hideErrors: true
  })
})
for (const signal of ['SIGTERM', 'SIGINT']) process.on(signal, () => session.leave())
session.start()
