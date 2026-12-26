// Wakes this session for Relay mail. The service touches one file as a hint; this mod
// then asks for a reservation and, once its own turn is over, submits one fixed prompt.
//
// The mod never sends Claude's credentials. It makes a key for this session, and the
// Pallium SessionStart hook hands that key to the pinned service. From then on both
// sides sign with it, so neither a file nor another listener can cause a prompt.
const NOTICE = frame => `Pallium Relay wake notice: new messages available. [pallium-wake:v1:${frame}]`
const SOURCES = ['startup', 'clear', 'resume']
const random = () => crypto.randomUUID().replaceAll('-', '')
const plain = path => path.replaceAll('\\', '/').toLowerCase()

const bytes = text => new TextEncoder().encode(text)
const sha256 = async data => new Uint8Array(await crypto.subtle.digest('SHA-256', data))
const hex = data => Array.from(data, byte => byte.toString(16).padStart(2, '0')).join('')
const join = (a, b) => { const all = new Uint8Array(a.length + b.length); all.set(a); all.set(b, a.length); return all }
// HMAC-SHA-256. The key is 64 characters, exactly one hash block, so it needs no padding.
async function sign(key, ...parts) {
  const block = bytes(key)
  const inner = await sha256(join(block.map(byte => byte ^ 0x36), bytes(parts.join(':'))))
  return hex(await sha256(join(block.map(byte => byte ^ 0x5c), inner)))
}

// Whether a person is at the prompt, as session.start says. Null until it does.
let interactive = null, waited = false, decide
const decision = new Promise(resolve => { decide = resolve })

// Each frame starts with its order: 4 hex digits for the loaded copy of this enrollment, then
// 8 for the wake. The service grants only a higher order, so a late copy of an old request gets
// nothing. The '8' marks this format; the random frames of earlier versions have a '4' there.
const frameOf = (generation, wake) => wake > 0xffffffff ? null
  : generation.toString(16).padStart(4, '0') + wake.toString(16).padStart(8, '0') + '8' + random().slice(13)

// Which start owns the marker. A start, or this copy's unload, takes it from every earlier one.
let starts = 0, resumed = false
const active = new Set()  // Owners of the starts still running, one per session and inbox.

// Writes the marker, or removes it without a value. One write finishes before the next begins,
// and a write whose start no longer owns the marker is skipped, so an old one never lands last.
// The host can refuse a write, or a hook can swallow it, so only a value read back counts.
let writes = Promise.resolve()
const mark = ($, at, value) => writes = writes.then(async () => {
  if (starts !== at) return false
  try {
    const text = value && JSON.stringify(value)
    const { deny } = (await $.env.set('PALLIUM_CLAUDE_CONSUMER', text)) ?? {}
    return deny === undefined && await $.env.get('PALLIUM_CLAUDE_CONSUMER') === text && starts === at
  } catch { return false }
})

let running = false, busy = false, hinted = false, enrollment = null, notify = null

const nudge = () => { if (notify) { const wake = notify; notify = null; wake() } }
const hint = () => { hinted = true; nudge() }

// The same pinned address the settings hooks use, never one found in a watched file.
async function call($, request) {
  const home = (await $.env.get('USERPROFILE')) || (await $.env.get('HOME'))
  const { port } = JSON.parse(await $.fs.read(home + '/.pallium/hooks/claude-wake-binding.json'))
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error('no pinned service')
  const response = await $.http.fetch(`http://127.0.0.1:${port}/internal/claude-wake/consumer`, {
    method: 'POST', redirect: 'manual', timeoutMs: 5000,
    headers: { 'content-type': 'application/json' }, body: JSON.stringify(request),
  })
  return response.status === 200 ? JSON.parse(response.text) : null
}

// An interactive host may ask before session.start has said. A -p run says only after this
// start is over, so the wait has a cap. Running into it means unknown, never interactive.
async function isInteractive($) {
  if (interactive === null && !waited) {
    try {
      if (await $.env.get('CLAUDE_CODE_ENTRYPOINT') === 'sdk-cli') return false
      waited = true
      await Promise.race([decision, $.clock.sleep(1000)])
    } catch { return false }
  }
  return interactive === true
}

const leave = async ($, owner) => {
  try { await call($, { op: 'leave', consumer_id: owner.id, mac: await sign(owner.key, 'leave', '') }) } catch {}
}

// Leaves an enrollment nothing uses any more. While a start still runs on it, that start decides.
const retire = ($, owner) => { if (!active.has(owner) && enrollment !== owner) void leave($, owner) }

async function take($, owner) {
  const answer = await call($, {
    op: 'take', consumer_id: owner.id, frame_id: owner.frame, mac: await sign(owner.key, 'take', owner.frame),
  })
  const delivery = answer?.delivery_id
  return typeof delivery === 'string' && /^relay-delivery-[0-9a-f]{32}$/.test(delivery) && answer.mac === await sign(owner.key, 'taken', owner.frame, delivery)
}

async function consume($) {
  for (;;) {
    if (!hinted || busy || !enrollment?.frame) { await new Promise(resolve => { notify = resolve }); continue }
    hinted = false
    const owner = enrollment
    try {
      // After a lost answer the next hint repeats the same frame, so nothing is reserved twice.
      if (await $.session.id() !== owner.session || !await take($, owner)) continue
      // The session may have changed while the answer was on its way.
      if (await $.session.id() !== owner.session || enrollment !== owner) continue
    } catch { continue }  // The service repeats the hint for as long as mail is due.
    const text = NOTICE(owner.frame)
    owner.frame = frameOf(owner.generation, ++owner.wake)  // Only after a confirmed grant.
    // Submitted once. If the outcome is unknown, the service keeps its fence.
    try { await $.prompt.submit({ text }) } catch {}
  }
}

// A reloaded copy continues the same enrollment, under a new generation that is saved before
// its first take. Anything unclear leaves it off until the next start. A child process never does.
async function resume($) {
  if (resumed || enrollment) return
  resumed = true
  const at = starts
  try {
    const { socket, key, session, path, generation: last } = JSON.parse(await $.env.get('PALLIUM_CLAUDE_CONSUMER') || '{}')
    if (!socket || socket !== await $.env.get('CLAUDE_CODE_MESSAGING_SOCKET') || session !== await $.session.id()) return
    if (typeof key !== 'string' || !/^[0-9a-f]{64}$/.test(key) || typeof path !== 'string' || !path) return
    // Earlier versions saved none. The count never wraps.
    if (last !== undefined && !(Number.isInteger(last) && last >= 1 && last < 0xffff)) return
    const generation = (last ?? 0) + 1
    const id = hex(await sha256(bytes(key)))
    if (!await mark($, at, { socket, key, session, path, generation })) return
    if (session !== await $.session.id() || starts !== at) return
    enrollment = { key, session, path, id, generation, wake: 1, frame: frameOf(generation, 1) }
    hinted = true
  } catch {}
}

export function register(on) {
  on('session.start', async ($, e, next) => {
    interactive = e.isInteractive === true
    decide()
    if (interactive) {
      await resume($)
      if (!running) { running = true; void consume($) }
    }
    return next(e)
  })
  on('classic.SessionStart', async ($, e, next) => {
    if (e.source === 'compact') return next(e)
    const at = ++starts
    const previous = enrollment
    enrollment = null
    // Set before the settings hooks run. A -p run keeps today's path.
    const socket = await $.env.get('CLAUDE_CODE_MESSAGING_SOCKET')
    // Overlapping starts of one session share an owner, so whichever hook registers last
    // registers the same key. The last one to finish removes it if none of them enrolled.
    const fresh = random() + random(), id = hex(await sha256(bytes(fresh))), generation = 1
    const owner = [...active].find(item => item.session === e.session_id && item.socket === socket)
      ?? { key: fresh, socket, session: e.session_id, id, generation, wake: 1, frame: frameOf(generation, 1), users: 0 }
    const { key } = owner
    active.add(owner)
    owner.users++
    try {
      if (!socket || !SOURCES.includes(e.source) || !await isInteractive($) || !await mark($, at, { socket, key, start: e.session_id })) {
        await mark($, at)
        if (previous) retire($, previous)
        const result = await next(e)
        if (starts !== at) owner.invited = true  // Its hook may still have read the invitation.
        return result
      }
      owner.invited = true
      const result = await next(e)
      const path = (result?.watchPaths ?? []).find(item => plain(item).endsWith(`/signals/${owner.id}/wake`))
      if (path) owner.path = plain(path)
      const kept = path && await mark($, at, { socket, key, session: owner.session, path: owner.path, generation })
      if (kept && starts === at) {
        enrollment = owner
        hint()  // Mail may have been waiting already.
      } else await mark($, at)  // The hook's output or the marker was lost. Skipped if a newer start took over.
      // The service already replaced an older enrollment of this same session.
      if (previous && !(kept && previous.session === owner.session)) retire($, previous)
      return result
    } finally {
      if (!--owner.users) {
        active.delete(owner)
        if (owner.invited) retire($, owner)
      }
    }
  })
  on('classic.FileChanged', async ($, e, next) => {
    const result = await next(e)
    if (enrollment && e.session_id === enrollment.session && plain(e.file_path) === enrollment.path) hint()
    return result
  })
  on('turn.start', async ($, e, next) => {
    if (!e.agentId) busy = true
    return next(e)
  })
  on('turn.complete', async ($, e, next) => {
    const result = await next(e)
    if (!e.agentId) { busy = false; nudge() }
    return result
  })
  on('session.end', async ($, e, next) => {
    if (e.reason === 'unload') {
      const at = ++starts, owner = enrollment
      enrollment = null
      await mark($, at)
      if (owner) await leave($, owner)
    }
    return next(e)
  })
}
