// One visit: the frames of ../README.md on stdin and stdout, and the end of the visit. The supervisor checked each
// frame, and this program checks what it uses again.
import { setTimeout as sleep } from 'node:timers/promises'
import { act, settled, state, tidy, until } from './actions.mjs'

const REQUEST_BYTES = 4096
const LEAVE_MS = 400 // the supervisor sends SIGKILL after 1 second
const TIDY_MS = 300 // items in a crafting field fall on the ground when she leaves, so the window closes first
const FRAME = { v: 'number', op: 'string', generation: 'string', session: 'string', visit: 'string', seq: 'number', deadline_ms: 'number' }
// The words of the server select a reason here. They go to no answer and to no log.
const KICKS = [['full', /server_full|server is full/], ['not_allowed', /whitelist|banned|unverified_username|not_authenticated/],
  ['version', /outdated|incompatible/], ['twice', /duplicate_login|logged in from another/], ['too_soon', /throttled/]]

const isObject = value => typeof value === 'object' && value !== null && !Array.isArray(value)

function kickReason (words) {
  let text = ''
  try { text = JSON.stringify(words).toLowerCase() } catch {} // an odd value has no reason of its own
  return KICKS.find(([, pattern]) => pattern.test(text))?.[0] ?? 'kicked'
}

export class Session {
  /** `connect` gives the bot of the library. `exit` ends the process. `begin` is the time from which `open` counts. */
  constructor ({ input, output, connect, exit, begin = performance.now() }) {
    Object.assign(this, { input, output, connect, exit, begin })
    this.bot = null; this.seq = 0; this.who = null; this.busy = false; this.ready = false; this.ending = null; this.gone = false
    this.over = new AbortController() // the reason tells why the visit is over
    this.over.signal.addEventListener('abort', () => { this.halt(); if (!this.busy) this.leave() })
  }

  start () {
    let kept = Buffer.alloc(0)
    this.input.on('data', chunk => {
      kept = Buffer.concat([kept, chunk])
      for (let end = kept.indexOf(10); end >= 0 && !this.ending; end = kept.indexOf(10)) {
        const line = kept.subarray(0, end); kept = kept.subarray(end + 1)
        if (line.length >= REQUEST_BYTES) this.leave(); else this.take(line.toString())
      }
      if (kept.length >= REQUEST_BYTES) this.leave()
    })
    for (const event of ['end', 'close', 'error']) this.input.on(event, () => this.leave())
    this.output.on('error', () => this.leave())
  }

  /** The request, or null when it does not fit this visit. */
  read (line) {
    let frame
    try { frame = JSON.parse(line) } catch { return null }
    const wants = frame?.op === 'act' ? { ...FRAME, action: 'object' } : FRAME
    if (!isObject(frame) || Object.keys(frame).length !== Object.keys(wants).length) return null
    if (Object.entries(wants).some(([key, type]) => typeof frame[key] !== type)) return null
    if (frame.v !== 1 || !(frame.deadline_ms >= 1 && frame.deadline_ms <= 60000) || frame.seq !== this.seq) return null
    if (frame.op === 'act' && !(isObject(frame.action) && typeof frame.action.name === 'string' && isObject(frame.action.args))) return null
    const { generation, session, visit } = frame; const who = [generation, session, visit].join('\n')
    if (this.who === null ? frame.op !== 'open' : !['act', 'close'].includes(frame.op) || who !== this.who) return null
    this.who = who
    return frame
  }

  async take (line) {
    const frame = this.busy ? null : this.read(line)
    if (!frame) return this.leave()
    this.busy = true; this.seq++
    // It ends before the deadline of the supervisor, so that the bot gets this answer.
    const end = (frame.op === 'open' ? this.begin : performance.now()) + frame.deadline_ms - Math.min(1000, frame.deadline_ms / 4)
    const left = () => end - performance.now(); const { signal } = this.over
    const timer = setTimeout(() => this.over.abort('deadline'), left())
    let answer
    try {
      if (frame.op === 'open') answer = await this.open(signal)
      else if (frame.op === 'act') answer = await act(this.bot, frame.action, signal, left)
      else { await this.disconnect(); answer = ['ok', '', {}] }
    } catch (error) {
      const reason = signal.aborted ? signal.reason : 'body_error'
      answer = frame.op === 'open' ? ['refused', reason === 'deadline' ? 'no_answer' : reason, {}] : ['unknown', reason, {}]
    }
    clearTimeout(timer)
    if (this.ending) return
    const [status, reason, data] = answer; const { v, generation, session, visit, seq } = frame
    this.output.write(JSON.stringify({ v, generation, session, visit, seq, status, reason, data }) + '\n')
    this.busy = false
    if (signal.aborted || status === 'unknown' || frame.op === 'close' || !this.ready) this.leave()
  }

  async open (signal) {
    const over = reason => this.over.abort(reason)
    const bot = this.bot = this.connect()
    bot.on('error', error => { if (error?.code === 'ECONNREFUSED') over('no_server') }) // each other end gives `end`
    bot.on('kicked', words => over(kickReason(words)))
    bot.on('end', () => { this.gone = true; over('connection') })
    // She can be dead from an earlier visit. A death in this visit ends it.
    bot.on('death', () => { if (this.ready) over('dead'); else bot.respawn() })
    await until(() => bot.entity && bot.health > 0, Infinity, signal)
    if (!await settled(bot.waitForChunksToLoad(), signal)) return ['refused', 'no_chunks', {}]
    await until(() => Number.isFinite(bot.time.timeOfDay ?? NaN), 2000, signal)
    this.ready = true
    return ['ok', '', state(bot)]
  }

  /** Stop what she does now. Before the login, the bot has none of these functions. */
  halt () {
    // A closed connection can refuse the packet. She sneaks until she is gone, so a slide ends at the edge of a block.
    try { this.bot?.clearControlStates?.(); this.bot?.setControlState?.('sneak', true) } catch {}
    try { this.bot?.stopDigging?.() } catch {}
  }

  async disconnect () {
    if (!this.bot || this.gone) return
    this.halt()
    // A packet that the server did not handle before the end of the connection is lost, so she waits for the answer.
    if (this.ready) await tidy(this.bot, AbortSignal.timeout(TIDY_MS)).catch(() => {})
    if (this.gone) return
    try { this.bot.end('disconnect.quitting') } catch { return } // no connection yet
    for (let waited = 0; !this.gone && waited < LEAVE_MS; waited += 20) await sleep(20)
  }

  /** The one end of the visit: no action after this, the connection closes, the process ends. */
  leave () {
    this.ending ??= (async () => {
      this.busy = true
      this.over.abort('left')
      await this.disconnect()
      this.exit(0)
    })()
    return this.ending
  }
}
