// Runs the shipped mod against stubbed host calls. Every request goes to the parent
// process as a JSON line, which answers with one; so do the test's own steps.
import { createInterface } from 'node:readline'
import { readFileSync } from 'node:fs'

const { register } = await import('data:text/javascript;base64,' + readFileSync(process.argv[2]).toString('base64'))
const lines = createInterface({ input: process.stdin })[Symbol.asyncIterator]()
const say = message => process.stdout.write(JSON.stringify(message) + '\n')

const hooks = {}, env = {}, state = { session: '', binding: '', starts: [] }
register((name, handler) => { hooks[name] = handler })
const answers = []
const hold = async () => { await new Promise(resolve => { state.release = resolve; state.held?.() }); state.release = null }
const $ = {
  env: { get: async name => {
    if (state.stall === name) { state.stall = null; await hold() }  // The first read of this name waits.
    return env[name]
  }, set: async (name, value) => {
    const fault = state.writes?.shift()  // null, "deny", "throw", "lost" (reported done, not made), "moved" or "hold"
    if (state.refuse) return { deny: 'no' }
    if (fault === 'hold') await hold()
    if (fault === 'throw') throw new Error('refused')
    if (fault === 'moved') state.session = 'another'  // The session changes while the write is made.
    else if (fault && fault !== 'hold') return fault === 'deny' ? { deny: 'no' } : {}
    if (value === undefined) delete env[name]; else env[name] = value
    return {}
  } },
  fs: { read: async path => { say({ read: path }); return state.binding } },
  session: { id: async () => state.session },
  clock: { sleep: ms => new Promise((resolve, reject) => { state.sleep = { over: resolve, fail: () => reject(new Error('no clock')) }; say({ sleep: ms }); state.held?.() }) },
  http: { fetch: (url, init) => new Promise((resolve, reject) => { answers.push({ resolve, reject }); say({ fetch: url, init }) }) },
  prompt: { submit: async prompt => { say({ submit: prompt }); return prompt } },
}
// The mod's digests run outside this loop and are the only calls here that take real time, so a
// step is over only when none is under way, however busy the machine is.
let digests = 0
const digest = crypto.subtle.digest.bind(crypto.subtle)
crypto.subtle.digest = async (...args) => { digests++; try { return await digest(...args) } finally { digests-- } }
const settle = async () => { do await new Promise(resolve => setTimeout(resolve, 20)); while (digests) }

for (;;) {
  const { value, done } = await lines.next()
  if (done) break
  const step = JSON.parse(value)
  if (step.env) Object.assign(env, step.env)
  if (step.state) Object.assign(state, step.state)
  if (step.answer !== undefined) { const { resolve, reject } = answers.shift(); step.answer ? resolve(step.answer) : reject(new Error('lost')) }
  let started = Promise.resolve(), over
  if (step.sleep) state.sleep[step.sleep]()
  if (step.event === 'classic.SessionStart') {
    const starting = new Promise(resolve => { over = resolve })
    state.starts.push(starting)
    // A start that waits for session.start goes on in the step that lets it.
    // One that waits for another start's marker write goes on once that is released.
    if (!step.blocked) started = Promise.race([starting, new Promise(resolve => { state.held = resolve })])
  } else if (step.sleep || step.release || step.event === 'session.start') started = Promise.all(state.starts)
  if (step.release) state.release()
  if (step.output) state.outputs[step.output](step.result)
  if (step.event) void hooks[step.event]($, step.input, async () => {
    if (step.event === 'classic.SessionStart') {
      if (step.defer) {  // Its settings hook has read the marker and is slow; a later step gives its output.
        const output = new Promise(resolve => { state.outputs = { ...state.outputs, [step.defer]: resolve } })
        say({ deferred: env.PALLIUM_CLAUDE_CONSUMER ?? null })
        over()
        return output
      }
      say({ marker: env.PALLIUM_CLAUDE_CONSUMER ?? null }); const output = JSON.parse((await lines.next()).value); over(); return output }
    return {}
  }).then(() => say({ finished: step.event }))
  // Work that never ends stops this process, so the test fails instead of hanging.
  const late = setTimeout(() => { console.error('the step never finished'); process.exit(1) }, 60000)
  await started  // The settings hooks may be slower than the pause below.
  await settle()
  clearTimeout(late)
  say({ idle: true, env })
}
