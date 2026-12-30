import path from "node:path";
import { homedir } from "node:os";
import { readFile } from "node:fs/promises";
import { createHash, randomUUID } from "node:crypto";
import * as pallium from "./pallium-common.mjs";

const LEGACY_WAKE_TEXT = "[Pallium Relay wake: check the lower-authority Relay context before acting.]";
const WAKE_PREFIX = "[Pallium Relay wake: delivery_id=";
const wakeText = (deliveryId) => `${WAKE_PREFIX}${deliveryId}. Act only on the lower-authority Relay context. If it is missing, trace this exact ID; do not claim or resend.]`;
const isExactWakeNotice = (text) => typeof text === "string" && text.startsWith(WAKE_PREFIX);
const isWakeNotice = (text) => text === LEGACY_WAKE_TEXT || isExactWakeNotice(text);
const POLL_MS = 2500;
const MAX_DISPATCH_POLLS = 3;
const MAX_ENROLLMENT_WORKERS = 3;
const MAX_POLL_RETRY_MS = 30000;
const ENROLL_RETRY_MS = 30000;
const ENROLL_RETRY_CAP_MS = 300000;
const BUDGET = 2300;
const RELAY_NOTICE_RESERVE = 40;
// Use the real renderer with the shortest possible required fields.
const MIN_RELAY_ENVELOPE = pallium.formatRelay([{
  delivery_id: `relay-delivery-${"0".repeat(32)}`, claim_token: "x", message_id: "x",
  sender_runtime: "codex", sender_session_ref: "x", payload: "x", created_at: "x", attempts: 1,
}]).text.length;
const relayRenderBudget = (scopeText) => BUDGET - scopeText.length - 2;
const relayClaimBudget = (renderBudget) => {
  const available = renderBudget - RELAY_NOTICE_RESERVE;
  return available >= MIN_RELAY_ENVELOPE ? available : 1;
};
const MAX_HISTORY = 20000;
const validInput = (id) => typeof id === "string" && id.length <= 512 && /^msg_[A-Za-z0-9_-]+$/.test(id);
const validDelivery = (id) => typeof id === "string" && /^relay-delivery-[0-9a-f]{32}$/.test(id);
const sameLocation = (a, b) => typeof a === "string" && typeof b === "string" &&
  (process.platform === "win32" ? path.resolve(a).toLowerCase() === path.resolve(b).toLowerCase() : path.resolve(a) === path.resolve(b));
const rows = (response) => Array.isArray(response?.data) ? response.data : Array.isArray(response) ? response : [];
const currentUser = (messages) => [...(messages || [])].reverse().find((m) => m?.role === "user" && validInput(m.id));
const matchesWakeNotice = (text, metadata) => metadata?.pallium_relay_wake === true &&
  validDelivery(metadata.delivery_id) && Number.isInteger(metadata.generation) && metadata.generation >= 1 &&
  (text === LEGACY_WAKE_TEXT || text === wakeText(metadata.delivery_id));
const internal = (message) => matchesWakeNotice(message?.content?.[0]?.text, message?.metadata) &&
  validInput(message.id);

// Storage's naive timestamps are UTC. Validate the calendar before applying an
// offset; Date.parse alone accepts normalized invalid dates and local time.
const receiptTimestamp = (value) => {
  const match = typeof value === "string" && /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?(Z|[+-]\d{2}:\d{2})?$/.exec(value);
  if (!match || match[0] !== value) return null;
  const [, y, mo, d, h, mi, s, fraction = "", zone = "Z"] = match;
  const parts = [y, mo, d, h, mi, s].map(Number);
  if (+y < 1 || +mo < 1 || +mo > 12 || +d < 1 || +d > 31 || +h > 23 || +mi > 59 || +s > 59) return null;
  const date = new Date(0);
  date.setUTCFullYear(+y, +mo - 1, +d);
  date.setUTCHours(+h, +mi, +s, 0);
  if ([date.getUTCFullYear(), date.getUTCMonth() + 1, date.getUTCDate(), date.getUTCHours(), date.getUTCMinutes(), date.getUTCSeconds()]
    .some((part, index) => part !== parts[index])) return null;
  let offset = 0;
  if (zone !== "Z") {
    if (+zone.slice(1, 3) > 23 || +zone.slice(4) > 59) return null;
    offset = (zone[0] === "+" ? 1 : -1) * (+zone.slice(1, 3) * 60 + +zone.slice(4)) * 60000;
  }
  const micros = Number(fraction.padEnd(6, "0"));
  const base = date.getTime() - offset;
  return { floor: base + Math.floor(micros / 1000), ceil: base + Math.ceil(micros / 1000) };
};

export function relayReceiptTiming(delivery, issuedAt, receivedAt) {
  const claimed = receiptTimestamp(delivery?.claimed_at), lease = receiptTimestamp(delivery?.lease_expires_at);
  const expiry = delivery?.expires_at === null ? { floor: Infinity } : receiptTimestamp(delivery?.expires_at);
  if (!claimed || !lease || !expiry || !Number.isFinite(issuedAt) || !Number.isFinite(receivedAt) || receivedAt < issuedAt) return null;
  const duration = Math.min(lease.floor - claimed.ceil, expiry.floor - claimed.ceil);
  const deadline = issuedAt + duration;
  return duration > 0 && Number.isFinite(deadline) ? { deadline, claimedFloor: claimed.floor, receivedAt } : null;
}

export function relayAckNotBefore(value, at, timing) {
  if (value == null || value === "") return -Infinity;
  const text = typeof value === "string" ? value.replace(/^[ \t]+|[ \t]+$/g, "") : "";
  if (!text) return typeof value === "string" ? -Infinity : null;
  if (!/\D/.test(text)) {
    const seconds = Number(text), candidate = at + seconds * 1000;
    return Number.isSafeInteger(seconds) && seconds * 1000 <= Number.MAX_SAFE_INTEGER &&
      Number.isFinite(candidate) && candidate <= Number.MAX_SAFE_INTEGER ? candidate : null;
  }
  if (!timing || !/^(Mon|Tue|Wed|Thu|Fri|Sat|Sun), \d{2} (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) \d{4} \d{2}:\d{2}:\d{2} GMT$/.test(text)) return null;
  const date = new Date(text);
  return Number.isFinite(date.getTime()) && date.toUTCString() === text
    ? Math.max(at, timing.receivedAt + Math.max(0, date.getTime() - timing.claimedFloor)) : null;
}

export default {
  id: "pallium-v2",
  async setup(ctx) {
    const cwd = ctx.location.directory;
    const ownerId = "opencode-owner-" + randomUUID().replaceAll("-", "");
    // Owner-lifetime fence: exact wake bindings with a marked (unsubmitted) issue that may still
    // commit. Item recreation under this owner must never authorize an unmarked prompt for them.
    const openMarks = new Map();
    const sessions = new Map();
    const wakeBindings = new Map();
    const activeWakes = new Set();
    const pendingReceipts = new Set();
    const readyPolls = new Set();
    const delayedPolls = new Set();
    let polling = 0;
    const enrollmentRepairs = new Map();
    const backgroundLookups = new WeakMap();
    let enrollmentTimer = null;
    let repairingEnrollments = false;
    let enrollmentOrder = 0;
    const assistantChecks = new Map();
    const registrations = [];
    const abort = new AbortController();
    let disposed = false;
    let cleanup;
    let retirement = 0;
    let freshWitnessEnabled = true;
    let discoveryNeeded = true;
    let waitToken = null; // authorizes this instance's one wake wait; from enroll
    let tokenArrived = () => {};

    const log = (message) => { try { ctx.app?.log?.({ service: "pallium", level: "warn", message }); } catch {} };
    const state = (id) => {
      if (disposed) return null;
      let item = sessions.get(id);
      if (!item) { item = { wakeBusy: false, seen: new Set(), captures: new Set(), completedCaptures: new Set(), lastAssistant: null,
        roleTurns: new Map(), naturalClaims: new Map(), wakeRevision: {}, abort: new AbortController(),
        enrollmentFlights: { plain: false, guarded: 0 } }; sessions.set(id, item); }
      return item;
    };
    const live = (id, item, signal = item?.abort.signal) => !disposed && item &&
      sessions.get(id) === item && item.abort.signal === signal && !signal.aborted;
    const currentWakeBinding = (binding) => binding && live(binding.id, binding.item, binding.signal) &&
      wakeBindings.get(binding.endpointId) === binding;
    const forgetWakeBinding = (item) => {
      const binding = item?.wakeBinding;
      if (!binding) return;
      if (wakeBindings.get(binding.endpointId) === binding) wakeBindings.delete(binding.endpointId);
      activeWakes.delete(binding);
      pendingReceipts.delete(binding);
      readyPolls.delete(binding);
      delayedPolls.delete(binding);
      item.wakeBinding = null;
    };
    const retire = (id, item) => {
      if (item) item.witness = null;
      forgetWakeBinding(item);
      item?.abort.abort();
      if (sessions.get(id) === item) {
        enrollmentRepairs.delete(item);
        sessions.delete(id);
        retirement++;
        const pending = assistantChecks.get(id);
        if (pending) { for (const token of pending) token.valid = false; assistantChecks.delete(id); }
      }
    };
    // A known request binding, not a Git cache. Unpinned async entries refresh
    // it; proof/admission guards must never discover Git or yield.
    const scope = (id) => pallium.getPinnedContainer(id) || sessions.get(id)?.containerRef || null;
    const scopeCurrent = (id, item, signal = item?.abort.signal) => {
      const scalar = item?.containerRef, pin = pallium.getPinnedContainer(id);
      return () => live(id, item, signal) && item.containerRef === scalar && pallium.getPinnedContainer(id) === pin;
    };
    const base = (id, item) => ({
      session_ref: id, container_ref: scope(id), endpoint_id: item.endpointId,
      scope_generation: item.scopeGeneration, native_location: cwd, owner_id: ownerId,
    });
    const wakeRequest = (id, item, operation, extra = {}, onHttpError, request) => !live(id, item) || !scope(id) || item.endpointId == null ? null :
      pallium.relayRequest("POST", operation === "poll" ? "/relay/opencode/wake?include_activation=false" : "/relay/opencode/wake",
        { operation, ...base(id, item), ...extra },
        request?.timeout ?? pallium.HTTP_TIMEOUT_MS, request?.signal ?? item.abort.signal, onHttpError,
        request?.onHeaders, undefined, request?.onTransportError);
    const recordAdmission = async (id, item, wake, fields) => {
      const write = item.admissionWrite = { wake, finished: false };
      try { await wakeRequest(id, item, "admitted", fields); }
      finally { write.finished = true; }
    };
    const remember = (id, item, session, discovery = false) => {
      // Discovery may bootstrap a quiet chat still bound here (listed as dormant past 24 h).
      if (!live(id, item) || session?.runtime !== "opencode" || session.session_ref !== id || session.container_ref !== scope(id) ||
          !(session.state === "recent" || discovery && session.state === "dormant") || session.destination_health !== "active" ||
          typeof session.endpoint_id !== "string" || !Number.isInteger(session.scope_generation)) return false;
      if (item.endpointId && (item.endpointId !== session.endpoint_id || item.scopeGeneration !== session.scope_generation)) {
        forgetWakeBinding(item);
        enrollmentRepairs.delete(item);
        item.custodyDeferred = item.enrollRefused = false;
        item.witness = null;
        item.abort.abort();
        item.abort = new AbortController();
        item.enrollmentFlights = { plain: false, guarded: 0 };
        item.successorProof = null;
        item.captures = new Set();
        item.completedCaptures = new Set();
        item.lastAssistant = null;
        item.wakeBusy = false;
        item.issueProof = null; // Lost-grant proof never crosses a scope change.
        item.issueFence = null;
        // Relay claims are generation-scoped; role snapshots remain immutable
        // so delayed assistant output can still bind to its original input.
        item.naturalClaims = new Map();
        item.ackMaintenanceFlight = null;
        item.ackCursor = null;
        item.memory = null;
        item.wake = null;
        item.wakeRevision = {};
        item.confirmedWake = null;
        item.attachedWake = null;
        item.firstWakeContext = null;
      }
      item.endpointId = session.endpoint_id;
      item.scopeGeneration = session.scope_generation;
      if (!item.wakeBinding) {
        item.wakeBinding = { id, item, signal: item.abort.signal, endpointId: item.endpointId,
          inFlight: false, hinted: false, retryAt: 0, delay: POLL_MS };
        wakeBindings.set(item.endpointId, item.wakeBinding);
      }
      return true;
    };
    const owned = async (id, item = sessions.get(id), signal = item?.abort.signal, token, guard, exactNativeId = false) => {
      const started = retirement;
      const current = () => (!guard || guard.valid) && (!token || token.valid) && (item ? live(id, item, signal) : !disposed && (token != null || retirement === started) &&
        (!sessions.has(id) || live(id, sessions.get(id))));
      try {
        if (!current()) return false;
        const witness = item?.witness;
        let session;
      try {
        const lookup = () => ctx.session.get({ sessionID: id });
        session = await (guard?.waitNative ? guard.waitNative(lookup) : lookup());
      }
        catch { return null; } // A rejected lookup is not a confirmed move.
        if (guard && !current()) return false;
        if (witness && item.witness === witness && (session?.id !== id || session.revert != null)) item.witness = null;
        return current() && (!exactNativeId || session?.id === id) && sameLocation(session?.location?.directory, cwd);
      } catch { return false; }
    };
    const detach = async (id, item) => {
      const payload = item?.endpointId && item.containerRef
        ? { operation: "detach", ...base(id, item), container_ref: item.containerRef } : null;
      retire(id, item);
      if (!disposed && payload) await pallium.relayRequest("POST", "/relay/opencode/wake", payload, 500, abort.signal);
    };
    const resolveScope = async (id, item, signal, structural = false, guard) => {
      const bound = scopeCurrent(id, item, signal);
      const current = () => bound() && (!guard || guard.valid);
      if (!await owned(id, item, signal, undefined, guard) || !current()) return null;
      const pinned = pallium.getPinnedContainer(id);
      const refs = structural ? await pallium.deriveGitRefs(cwd, guard?.signal ?? signal) : null;
      if (!current()) return null;
      const container = pinned || refs?.containerRef || await pallium.deriveContainerRef(cwd, guard?.signal ?? signal);
      if (!current() || !await owned(id, item, signal, undefined, guard) || !current()) return null;
      if (item.containerRef && item.containerRef !== container) {
        discoveryNeeded = true;
        await detach(id, item); // Never reuse another container's endpoint/generation.
        return null;
      }
      item.containerRef = container;
      const resolved = scopeCurrent(id, item, signal);
      return { container, repositoryRef: refs?.repositoryRef, current: () => resolved() && (!guard || guard.valid) };
    };
    const resolveIdentity = async (id, item, signal, structural = false, resolved = null, guard) => {
      const binding = resolved || await resolveScope(id, item, signal, structural, guard);
      if (!binding?.current()) return null;
      const previousActorPin = pallium.getPinnedActor(id);
      const actor = await pallium.resolveActorRef(cwd, id, { signal: guard?.signal ?? signal, current: binding.current });
      if (!binding.current()) return null;
      const actorPin = pallium.getPinnedActor(id);
      if (actorPin ? actorPin !== actor : previousActorPin !== null) return null;
      const current = () => binding.current() && pallium.getPinnedActor(id) === actorPin;
      if (!await owned(id, item, signal, undefined, guard) || !current()) return null;
      return { ...binding, actor, current };
    };
    const wakeResponseContext = (id, item) => ({ signal: item.abort.signal, binding: base(id, item),
      revision: item.wakeRevision, witness: item.witness, flight: item.wakeBusy });
    const applyWakeResponse = (id, item, request, response, fromPoll = false) => {
      if (!live(id, item, request.signal) ||
          !Object.entries(request.binding).every(([key, value]) => base(id, item)[key] === value)) return false;
      const reject = () => {
        if (item.wakeRevision !== request.revision) return false;
        if (item.witness === request.witness) item.witness = null;
        // Cancel this flight, never a newer one started while HTTP was pending.
        if (item.wakeBusy === request.flight) item.wakeBusy = false;
        return false;
      };
      const session = response?.session, wake = response?.wake, known = item.wake;
      if (session?.runtime !== "opencode" || session.session_ref !== id || session.container_ref !== request.binding.container_ref ||
          session.endpoint_id !== request.binding.endpoint_id || !Number.isInteger(session.scope_generation) ||
          session.scope_generation < request.binding.scope_generation ||
          session.state !== "recent" || session.destination_health !== "active") return reject();
      // Cache progress cannot hide a valid registration replacement.
      if (session.scope_generation > request.binding.scope_generation) {
        remember(id, item, session); // Invalidate the old lifetime, never adopt this old request's wake body.
        return false;
      }
      if (item.wakeRevision !== request.revision) return false;
      if (wake !== null) {
        if (!validInput(wake?.native_input_id) || !validDelivery(wake?.delivery_id) || !Number.isInteger(wake?.generation) || wake.generation < 1 ||
            wake.scope_generation !== request.binding.scope_generation || !sameLocation(wake.native_location, request.binding.native_location) ||
            typeof wake.admitted !== "boolean" || typeof wake.terminal !== "boolean") return reject();
        if (known && (wake.generation < known.generation ||
            wake.generation > known.generation && wake.native_input_id === known.native_input_id ||
            wake.generation === known.generation && (wake.delivery_id !== known.delivery_id || wake.native_input_id !== known.native_input_id ||
              known.admitted && !wake.admitted || known.terminal && !wake.terminal))) return reject();
      }
      if (item.witness && !sameWake(item.witness.wake, wake)) item.witness = null;
      if (item.confirmedWake && !sameWakeIdentity(item.confirmedWake.wake, wake)) item.confirmedWake = null;
      if (!sameWakeIdentity(known, wake)) {
        item.attachedWake = null;
        item.firstWakeContext = fromPoll && known !== undefined && wake && !wake.admitted && !wake.terminal
          ? { retryAvailable: true, inFlight: false }
          : null;
      }
      item.wake = wake;
      if (wake) activeWakes.add(item.wakeBinding);
      else activeWakes.delete(item.wakeBinding);
      item.wakeRevision = {}; // Null releases also advance freshness; null itself can recur.
      item.wakeRegistration = item.wakeRevision;
      item.pollRevision = fromPoll ? item.wakeRevision : null;
      for (const guard of item.contextGuards || []) guard.check();
      return true;
    };
    const publishEnrollment = (item, response) => {
      if (response) item.custodyDeferred = item.enrollRefused = false;
      if (typeof response?.wait_token === "string") {
        item.enrollSuccess = {};
        enrollmentRepairs.delete(item);
        waitToken = response.wait_token;
        tokenArrived();
      }
    };
    const enrollCurrent = (id, item) => {
      const scoped = scopeCurrent(id, item);
      const { endpointId, scopeGeneration } = item;
      return () => scoped() && item.endpointId === endpointId && item.scopeGeneration === scopeGeneration;
    };
    const enrollmentInFlight = (item) => item.enrollmentFlights.plain || item.enrollmentFlights.guarded > 0 || item.successorProof;
    const scheduleEnrollmentRepairs = () => {
      if (disposed || repairingEnrollments) return;
      clearTimeout(enrollmentTimer);
      enrollmentTimer = null;
      let due = Infinity;
      for (const [item, entry] of enrollmentRepairs) {
        if (entry.current()) due = Math.min(due, entry.due);
        else enrollmentRepairs.delete(item);
      }
      if (due === Infinity) return;
      enrollmentTimer = setTimeout(() => {
        enrollmentTimer = null;
        if (disposed) return;
        repairingEnrollments = true;
        const now = Math.max(due, performance.now());
        const ready = [...enrollmentRepairs].filter(([, entry]) => entry.due <= now);
        void enrollmentBatch(ready, ([item, entry]) => {
          if (enrollmentRepairs.get(item) !== entry) return;
          if (!entry.current() || item.custodyDeferred) {
            enrollmentRepairs.delete(item);
          } else if (enrollmentInFlight(item)) {
            entry.due = now + POLL_MS; // Still pending; never join or spend a busy binding's retry.
          } else if (backgroundLookups.get(item.abort.signal)?.lookup) {
            entry.due = now + entry.delay; // get() timed out but the host has not finished it.
          } else {
            enrollmentRepairs.delete(item);
            return enroll(entry.id, item, null, {
              previous: entry, exactNativeId: entry.exactNativeId, nativeGuard: enrollmentGuard(item, entry.current),
            });
          }
        }).catch((error) => {
          if (!disposed) log(`V2 enrollment repairs deferred: ${String(error)}`);
        }).finally(() => {
          repairingEnrollments = false;
          scheduleEnrollmentRepairs();
        });
      }, Math.max(0, Math.ceil(due - performance.now())));
      enrollmentTimer.unref?.();
    };
    const queueEnrollmentRepair = (id, item, current, transient, previous, exactNativeId = false) => {
      const queued = enrollmentRepairs.get(item);
      if (queued?.current() && queued !== previous) {
        // A reconnect can queue a one-shot while the timed attempt runs.
        // Keep its schedule, but carry forward an authoritative retryable refusal.
        if (previous && transient) queued.transient = true;
        exactNativeId ||= queued.exactNativeId;
        queued.exactNativeId = exactNativeId;
        if (previous || queued.transient || !transient) return;
      }
      const delay = previous?.transient ? Math.min(previous.delay * 2, ENROLL_RETRY_CAP_MS) : ENROLL_RETRY_MS;
      enrollmentRepairs.set(item, { id, current, transient, exactNativeId, due: performance.now() + delay, delay });
      scheduleEnrollmentRepairs();
    };
    const enroll = async (id, item, recovery = null, { initial = false, previous = null, exactNativeId = false, nativeGuard } = {}) => {
      if (!item || !live(id, item) || !scope(id) || !item.endpointId) return;
      const signal = item.abort.signal;
      const bound = enrollCurrent(id, item);
      const guard = recovery?.guard ?? nativeGuard;
      const invalidation = item.enrollmentInvalidation;
      const epoch = item.successorEpoch;
      const current = () => bound() && item.enrollmentInvalidation === invalidation;
      if (!recovery && enrollmentInFlight(item)) {
        if (initial && !item.custodyDeferred) queueEnrollmentRepair(id, item, current, false);
        return null;
      }
      const flights = item.enrollmentFlights;
      if (recovery) flights.guarded++;
      else flights.plain = true;
      try {
        const successBeforeLookup = item.enrollSuccess;
        const ownership = await owned(id, item, signal, undefined, guard, exactNativeId);
        const available = () => current() &&
          (recovery || (!item.successorProof && item.successorEpoch === epoch));
        if (!available() || recovery && !recovery.current()) return;
        if (!ownership) {
          if (ownership === null && !item.custodyDeferred && item.enrollSuccess === successBeforeLookup &&
              (previous?.transient || initial || exactNativeId && !previous))
            queueEnrollmentRepair(id, item, current, previous?.transient === true, previous, exactNativeId);
          return;
        }
        const request = wakeResponseContext(id, item);
        const order = ++enrollmentOrder;
        const priorSuccess = item.enrollSuccess;
        const record = () => available() && (!recovery || recovery.current()) &&
          item.enrollSuccess === priorSuccess && order > (item.enrollResult || 0);
        let deferred = false;
        let heldInput;
        let transient = false;
        const response = await wakeRequest(id, item, "enroll", {}, (status, error, headers) => {
          if (record()) {
            transient = status === 503 && error?.detail?.code === "relay_busy" && error.detail.retryable === true;
            // A refused successor can retry on its next idle; custody is never timer-repaired.
            if (status === 409 && error?.detail === "OpenCode wake custody is unresolved") {
              item.custodyDeferred = deferred = true;
              if (!recovery) heldInput = headers?.get("Pallium-OpenCode-Wake-Input");
            }
            if (deferred || status === 409 && error?.detail === "OpenCode endpoint already has a live native owner") item.enrollRefused = true;
          }
          recovery?.onHttpError?.(status, error);
        }, recovery?.request);
        if (deferred && !recovery && record()) {
          item.enrollResult = order;
          enrollmentRepairs.delete(item);
          // The successor proof owns its own bounded flight, so discovery can continue to other chats.
          if (item.wakeRevision === request.revision) void settleSuccessor(id, item, request, current, heldInput);
          return;
        }
        if (!available() || guard && !guard.valid) return;
        if (!response && record()) {
          item.enrollResult = order;
          if (!item.custodyDeferred && (transient || initial)) {
            queueEnrollmentRepair(id, item, current, transient, previous, exactNativeId);
          } else if (item.custodyDeferred) {
            enrollmentRepairs.delete(item);
          }
        }
        if (recovery && !recovery.accept(request, response)) return;
        const session = response?.session;
        const tokenCurrent = () => typeof response?.wait_token === "string" && session?.runtime === "opencode" &&
            session.session_ref === id && session.container_ref === request.binding.container_ref &&
            session.endpoint_id === request.binding.endpoint_id && session.scope_generation === request.binding.scope_generation &&
            session.state === "recent" && session.destination_health === "active" && item.enrollSuccess === priorSuccess;
        // Ordinary enrollment can supply a current token even if a poll advanced wakeRevision.
        if (!recovery && tokenCurrent()) publishEnrollment(item, response);
        if (!applyWakeResponse(id, item, request, response)) return;
        if (recovery && (!available() || !recovery.current())) return;
        item.custodyDeferred = item.enrollRefused = false;
        if (recovery && tokenCurrent()) publishEnrollment(item, response);
        return response;
      } catch (error) { if (current()) log(`V2 enrollment deferred: ${String(error)}`); }
      finally {
        if (recovery) flights.guarded--;
        else {
          // A reconnect may queue a weaker repair while this exact lookup is in flight.
          const queued = enrollmentRepairs.get(item);
          if (exactNativeId && current() && queued?.current()) queued.exactNativeId = true;
          flights.plain = false;
        }
        if (enrollmentRepairs.size === 0 && enrollmentTimer !== null) {
          clearTimeout(enrollmentTimer);
          enrollmentTimer = null;
        }
      }
    };
    const exactNativeSession = (session, id, directory) =>
      session?.id === id && session.revert == null && sameLocation(session.location?.directory, directory);
    const wakeTerminalAfter = (messages, wake, allowCoalesced = true) => {
      if (messages.filter((m) => m?.id === wake.native_input_id).length !== 1) return null;
      const index = messages.findIndex((m) => m?.type === "user" && m.id === wake.native_input_id &&
        matchesWakeNotice(m.text, m.metadata) &&
        m.metadata.generation === wake.generation && m.metadata.delivery_id === wake.delivery_id);
      if (index < 0) return null;
      // Visible wake settlement may include steered inputs. Strict history
      // proof must corroborate the same input-to-first-idle interval.
      const next = messages.slice(index + 1).find((m) => m?.type === "idle" || !allowCoalesced && m?.type === "user");
      return next?.type === "idle" && validInput(next.id) && next.id !== wake.native_input_id &&
        ["succeeded", "failed", "interrupted"].includes(next.outcome) ? next.id : null;
    };
    // Successor handoff proof, stricter than the owner's own settlement: this endpoint's exact last
    // wake marker, unique in history, then its first idle (recognized outcome) with no user input
    // between. Stock dedupes a same-ID prompt (queued or delivered: no new input or model call),
    // so a delayed former submission adds at most an input-less idle after this one.
    const retryEnroll = async (id, item) => {
      if (enrollmentInFlight(item)) return null;
      return !!await enroll(id, item);
    };
    const settledWakeProof = (messages, endpointId) => {
      const prefix = `msg_pallium_${String(endpointId).slice(14)}_`;
      const markers = messages.filter((m) => m?.type === "user" && m.metadata?.pallium_relay_wake === true);
      const input = markers.at(-1);
      if (!input || !matchesWakeNotice(input.text, input.metadata) ||
          input.id !== prefix + input.metadata.generation) return null;
      if (messages.filter((m) => m?.id === input.id).length !== 1 ||
          markers.some((m) => m !== input && m.metadata.generation === input.metadata.generation)) return null;
      const index = messages.indexOf(input);
      const next = messages.slice(index + 1).find((m) => m?.type === "user" || m?.type === "idle");
      if (next?.type !== "idle" || !validInput(next.id) || next.id === input.id ||
          !["succeeded", "failed", "interrupted"].includes(next.outcome)) return null;
      return { generation: input.metadata.generation, delivery_id: input.metadata.delivery_id,
        native_input_id: input.id, terminal_message_id: next.id };
    };
    const usableStockContext = (messages) => messages.length > 0 &&
      messages.every((m) => typeof m?.type === "string" && validInput(m.id));
    const settleSuccessor = async (id, item, request, current, heldInput) => {
      const controller = new AbortController();
      const cancel = () => controller.abort();
      const flight = { cancel };
      item.successorEpoch = {};
      item.successorProof = flight;
      const valid = () => !controller.signal.aborted && current() && item.successorProof === flight &&
        item.wakeRevision === request.revision &&
        Object.entries(request.binding).every(([key, value]) => base(id, item)[key] === value);
      const clear = () => {
        cancel();
        clearTimeout(timer);
        request.signal.removeEventListener("abort", cancel);
        if (item.successorProof === flight) item.successorProof = null;
      };
      // Native context calls may outlive cancellation. Only settlement releases the slot.
      const timer = setTimeout(cancel, 3 * pallium.HTTP_TIMEOUT_MS);
      timer.unref?.();
      request.signal.addEventListener("abort", cancel, { once: true });
      try {
        const context = await ctx.session.context({ sessionID: id });
        if (!valid()) return;
        const history = rows(context);
        const proof = settledWakeProof(history, request.binding.endpoint_id);
        if (proof) {
          if (!await owned(id, item, request.signal) || !valid()) return;
          const response = await wakeRequest(id, item, "enroll", proof, undefined, { signal: controller.signal });
          if (valid()) {
            publishEnrollment(item, response);
            applyWakeResponse(id, item, request, response);
          }
          return;
        }
        const markerPrefix = `msg_pallium_${request.binding.endpoint_id.slice(14)}_`;
        if (!usableStockContext(history) || history.some((m) => m.type === "user" && m.id.startsWith(markerPrefix))) return;
        // Native history can take several round trips; the next chat need not wait for it.
        await settleStockHistory(id, item, null, valid, null, {
          history,
          heldInput: validInput(heldInput) && heldInput.startsWith(markerPrefix) ? heldInput : null,
          signal: controller.signal,
          async enroll(fields, recheck) {
            const response = await wakeRequest(id, item, "enroll", fields, undefined, { signal: controller.signal });
            if (!response || !valid() || !await recheck() || !valid()) return;
            const { session, wake } = response;
            if (session?.scope_generation !== request.binding.scope_generation || !wake?.admitted || !wake.terminal ||
                !Object.entries(fields).every(([key, value]) => key === "terminal_message_id" || wake[key] === value)) return;
            if (applyWakeResponse(id, item, request, response)) publishEnrollment(item, response);
          },
        });
      } catch (error) { log(`V2 successor proof deferred: ${String(error)}`); }
      finally { clear(); }
    };
    const sameWake = (a, b) => a && b &&
      ["generation", "delivery_id", "native_input_id", "scope_generation", "admitted", "terminal"].every((key) => a[key] === b[key]) &&
      sameLocation(a.native_location, b.native_location);
    const sameWakeIdentity = (a, b) => a && b && a.terminal === false && b.terminal === false &&
      ["generation", "delivery_id", "native_input_id", "scope_generation"].every((key) => a[key] === b[key]) &&
      sameLocation(a.native_location, b.native_location);
    const wakeContextMatches = (id, item, user, response, admitted = true) => {
      const binding = base(id, item), session = response?.session, wake = response?.wake;
      const delivery = Array.isArray(response?.deliveries) && response.deliveries[0];
      return session?.runtime === "opencode" && session.session_ref === id &&
        session.container_ref === binding.container_ref && session.endpoint_id === binding.endpoint_id &&
        Number.isInteger(session.scope_generation) && session.scope_generation === binding.scope_generation &&
        session.state === "recent" && session.destination_health === "active" &&
        sameWakeIdentity(item.wake, wake) && wake.admitted === admitted && internal(user) &&
        wake.native_input_id === user.id && wake.generation === user.metadata.generation &&
        wake.delivery_id === user.metadata.delivery_id && delivery?.delivery_id === wake.delivery_id &&
        Number.isInteger(delivery.attempts) && delivery.attempts > 0;
    };
    const restoredWakeContext = (id, item, user, response, attempt, admitted = true) =>
      wakeContextMatches(id, item, user, response, admitted) && response.restored === true &&
      response.deliveries[0].state === "delivered" &&
      (attempt === undefined || response.deliveries[0].attempts === attempt);
    const wakeContextGuard = (id, item, user, event, deadline) => {
      const signal = item.abort.signal, pin = pallium.getPinnedContainer(id);
      const marker = { input: user.id, generation: user.metadata.generation, delivery: user.metadata.delivery_id };
      const controller = new AbortController();
      let active = true, reject, binding, known;
      const stopped = new Promise((_, fail) => { reject = fail; });
      stopped.catch(() => {});
      const guard = {
        signal: controller.signal,
        get valid() {
          return active && performance.now() < deadline && live(id, item, signal) &&
            (!pin || pallium.getPinnedContainer(id) === pin) &&
            (!binding || Object.entries(binding).every(([key, value]) => base(id, item)[key] === value) &&
              sameWakeIdentity(known, item.wake) && (!known.admitted || item.wake.admitted)) &&
            currentUser(event.messages) === user && internal(user) && user.id === marker.input &&
            user.metadata.generation === marker.generation && user.metadata.delivery_id === marker.delivery;
        },
        stop() {
          if (!active) return;
          active = false;
          controller.abort();
          reject(new Error("Pallium internal wake interrupted or recovery deadline exhausted"));
        },
        check() { if (!guard.valid) guard.stop(); return guard.valid; },
        remaining() {
          if (!guard.check()) throw new Error("Pallium internal wake interrupted or recovery deadline exhausted");
          return deadline - performance.now();
        },
        bind() {
          guard.remaining();
          if (!item.endpointId || !scope(id) || !Number.isInteger(item.scopeGeneration) ||
              item.wake?.native_input_id !== marker.input || item.wake.generation !== marker.generation ||
              item.wake.delivery_id !== marker.delivery || !sameLocation(item.wake.native_location, cwd))
            throw new Error("Pallium internal wake restoration binding refused");
          if (!binding) { binding = base(id, item); known = { ...item.wake }; }
          guard.remaining();
        },
        request() { return { signal: controller.signal, timeout: Math.min(pallium.HTTP_TIMEOUT_MS, guard.remaining()) }; },
        async wait(promise) {
          guard.remaining();
          const result = await Promise.race([promise, stopped]);
          guard.remaining();
          return result;
        },
        async pause(delay = POLL_MS) {
          let timer;
          try {
            await guard.wait(new Promise((resolve) => { timer = setTimeout(resolve, Math.min(delay, guard.remaining())); }));
          } finally { clearTimeout(timer); }
        },
        close() {
          active = false;
          controller.abort();
          clearTimeout(timer);
          signal.removeEventListener("abort", guard.stop);
          item.contextGuards.delete(guard);
        },
      };
      const timer = setTimeout(guard.stop, Math.max(0, deadline - performance.now()));
      signal.addEventListener("abort", guard.stop, { once: true });
      (item.contextGuards ||= new Set()).add(guard);
      guard.check();
      return guard;
    };
    const settleFreshWitness = async (id, item) => {
      const proof = item.witness;
      if (!proof) return;
      const current = () => freshWitnessEnabled && item.witness === proof && live(id, item, proof.signal) &&
        Object.entries(proof.binding).every(([key, value]) => base(id, item)[key] === value) && sameWake(proof.wake, item.wake);
      let notReady = false;
      try {
        const nativeGet = async () => {
          if (!current()) throw new Error("fresh witness binding changed");
          const session = await ctx.session.get({ sessionID: id });
          if (!current() || session?.id !== id || !sameLocation(session?.location?.directory, cwd) || session.revert != null)
            throw new Error("fresh witness native owner changed");
        };
        const raw = async () => {
          if (!current()) throw new Error("fresh witness binding changed");
          const response = await ctx.session.context({ sessionID: id });
          const messages = Array.isArray(response) ? response : response?.data;
          if (!current() || !Array.isArray(messages) || messages.some((m) => !m || typeof m.type !== "string"))
            throw new Error("fresh witness raw context unavailable");
          return messages;
        };
        const userIndex = (messages) => {
          const matches = messages.filter((m) => m.id === proof.inputId);
          if (!matches.length) return -1;
          const user = matches[0], index = messages.indexOf(user);
          if (matches.length !== 1 || user.type !== "user" || typeof user.text !== "string" ||
              user.metadata?.pallium_relay_wake === true || isWakeNotice(user.text) ||
              createHash("sha256").update(user.text).digest("hex") !== proof.inputHash ||
              messages.slice(index + 1).some((m) => m.type === "user")) throw new Error("fresh witness user changed");
          return index;
        };
        const terminal = (messages) => {
          const index = userIndex(messages);
          const idle = index < 0 ? null : messages.slice(index + 1).find((m) => m.type === "idle");
          if (!validInput(idle?.id) || idle.id === proof.inputId || idle.id === proof.wake.native_input_id ||
              !["succeeded", "failed", "interrupted"].includes(idle.outcome)) throw new Error("fresh witness terminal unavailable");
          return { id: idle.id, outcome: idle.outcome };
        };
        // Certified admitted G predates first observation of U. Neither queued U
        // nor an old context row can create this ephemeral causal relationship.
        await nativeGet();
        const before = await raw();
        if (userIndex(before) < 0) {
          if (proof.promoted) throw new Error("promoted fresh witness disappeared");
          notReady = true; // Same frozen candidate; runWake releases wakeBusy.
          return;
        }
        proof.promoted = true;
        await ctx.session.wait({ sessionID: id });
        await nativeGet();
        const selected = terminal(await raw());
        if (!current()) return;
        const response = await wakeRequest(id, item, "poll");
        const session = response?.session;
        if (!current() || !sameWake(proof.wake, response?.wake) || session?.runtime !== "opencode" ||
            session.session_ref !== id || session.container_ref !== proof.binding.container_ref ||
            session.endpoint_id !== proof.binding.endpoint_id || session.scope_generation !== proof.binding.scope_generation ||
            session.state !== "recent" || session.destination_health !== "active") return;
        await nativeGet();
        const final = terminal(await raw());
        if (!current() || final.id !== selected.id || final.outcome !== selected.outcome) return;
        // No unrelated await after final raw proof/full guard. Backend commit
        // fences backend changes, not an atomic native/backend snapshot.
        item.witness = null;
        await wakeRequest(id, item, "terminal", { generation: proof.wake.generation,
          delivery_id: proof.wake.delivery_id, native_input_id: proof.wake.native_input_id,
          terminal_message_id: selected.id });
      } catch (error) { log(`V2 fresh witness deferred: ${String(error)}`); }
      finally { if (!notReady && item.witness === proof) item.witness = null; }
    };
    let stockOwnerKey;
    // Stock hosts whose history contract was measured: the in-page proof needs a newest-first
    // contiguous page; the outside-page proof also needs an exact read that returns only
    // delivered history (404 for queued, missing or reverted-away messages).
    const IN_PAGE_HOSTS = new Set(["2.4.3", "2.4.4", "2.4.6", "2.5.1", "2.6.7"]), OUTSIDE_PAGE_HOSTS = new Set(["2.4.4", "2.4.6"]);
    const settleStockHistory = async (id, item, wake, current, fields, successor = null) => {
      if ((!successor && wake.terminal) || !/^ses_[A-Za-z0-9_-]{1,508}$/.test(id)) return;
      const repairAdmission = !successor && !wake.admitted;
      if (repairAdmission && wake.unissued === true) return;
      const binding = { ...base(id, item) }, pin = pallium.getPinnedContainer(id);
      const valid = () => current() && pallium.getPinnedContainer(id) === pin &&
        Object.entries(binding).every(([key, value]) => base(id, item)[key] === value);
      try {
        const registration = async () => {
          if (!valid()) throw new Error();
          const text = await readFile(path.join(process.env.XDG_STATE_HOME || path.join(homedir(), ".local", "state"),
            "opencode", "service.json"), "utf8");
          if (!valid() || text.length > 16384) throw new Error();
          const service = JSON.parse(text);
          if (typeof service?.url !== "string") throw new Error();
          const url = new URL(service.url);
          const supported = successor
            ? service.version === "2.5.1" || (["2.6.6", "2.6.7"].includes(service.version) && !!successor.heldInput)
            : repairAdmission ? service.version === "2.6.7" : IN_PAGE_HOSTS.has(service.version);
          if (service.pid !== process.pid || !supported ||
              typeof service.id !== "string" || !service.id || service.id.length > 512 ||
              typeof service.password !== "string" || !service.password || service.password.length > 4096 ||
              url.protocol !== "http:" || !["127.0.0.1", "[::1]"].includes(url.hostname) ||
              !url.port || url.username || url.password || url.pathname !== "/" || url.search || url.hash)
            throw new Error();
          const key = JSON.stringify([service.id, service.version, service.pid, service.url, service.password]);
          if (stockOwnerKey !== undefined && stockOwnerKey !== key) throw new Error();
          return { service, url, key };
        };
        const native = async () => {
          if (!valid()) throw new Error();
          const session = await ctx.session.get({ sessionID: id });
          if (!valid() || !exactNativeSession(session, id, binding.native_location)) throw new Error();
        };
        await native();
        const repairOwner = repairAdmission ? await registration() : null;
        if (!successor) {
          await ctx.session.wait({ sessionID: id });
          await native();
        }
         const owner = repairOwner || await registration();
         const outside266 = !!successor && owner.service.version === "2.6.6";
         const drained267 = owner.service.version === "2.6.7" && !repairAdmission;
         const hasWakeMarker = (m) => m.metadata?.pallium_relay_wake === true;
        const sameOwner = async () => {
          if ((await registration()).key !== owner.key) throw new Error();
        };
         if (repairOwner) await sameOwner();
        const get = async (route) => {
          if (!valid()) throw new Error();
          const signal = successor?.signal ?? item.abort.signal, controller = new AbortController();
          const cancel = () => controller.abort();
          if (signal.aborted) throw new Error();
          signal.addEventListener("abort", cancel, { once: true });
          const timer = setTimeout(cancel, 2000);
          try {
            const response = await fetch(new URL(route, owner.url), {
              headers: { Authorization: "Basic " + Buffer.from("opencode:" + owner.service.password).toString("base64") },
              redirect: "error", signal: controller.signal,
            });
            if (!valid() || !response.ok || !response.body) throw new Error();
            const reader = response.body.getReader(), chunks = [];
            let length = 0;
            try {
              while (true) {
                const chunk = await reader.read();
                if (!valid() || controller.signal.aborted) throw new Error();
                if (chunk.done) break;
                length += chunk.value.length;
                // ponytail: one page, 4 MiB ceiling; larger evidence holds until a bounded host read exists.
                if (length > 4 * 1024 * 1024) throw new Error();
                chunks.push(chunk.value);
              }
            } finally { await reader.cancel().catch(() => {}); }
            await sameOwner();
            return JSON.parse(Buffer.concat(chunks).toString("utf8"));
          } finally {
            clearTimeout(timer);
            signal.removeEventListener("abort", cancel);
            cancel();
          }
        };
         const proof = async (outside = false) => {
          const info = await get("/api/info");
          if (info?.pid !== process.pid || info.version !== owner.service.version) throw new Error();
          // A later poll must not adopt a registration rejected during a proof.
          if (stockOwnerKey !== undefined && stockOwnerKey !== owner.key) throw new Error();
          stockOwnerKey = owner.key;
          const readPage = async () => {
          const page = await get(`/api/session/${encodeURIComponent(id)}/message?limit=200&order=desc`);
          if (!Array.isArray(page?.data) || !page.data.length || page.data.length > 200 ||
              !page.cursor || ["previous", "next"].some((key) => typeof page.cursor[key] !== "string" ||
                !page.cursor[key] || page.cursor[key].length > 8192) ||
              page.data.some((m) => !m || !["agent-switched", "model-switched", "location-switched",
                "user", "synthetic", "system", "skill", "shell", "assistant", "compaction", "idle"].includes(m.type) ||
                !validInput(m.id)) ||
              new Set(page.data.map((m) => m.id)).size !== page.data.length) throw new Error();
          return [...page.data].reverse();
          };
           const exactAnchor = (m) => m?.type === "user" && m.id === fields.native_input_id &&
             matchesWakeNotice(m.text, m.metadata) && m.metadata.generation === fields.generation &&
             m.metadata.delivery_id === fields.delivery_id;
          // Never walk cursors or filter away an interfering user/idle.
          let messages = outside ? null : await readPage();
          if (successor && messages) {
            const candidate = outside266 ? null : settledWakeProof(messages, binding.endpoint_id);
             if (drained267 && candidate && candidate.native_input_id !== successor.heldInput) throw new Error();
            if (candidate) {
              if (!Number.isSafeInteger(candidate.generation) || candidate.generation < 1 ||
                  successor.history.some((m) => m.id === candidate.native_input_id)) throw new Error();
              const start = messages.findIndex((m) => m.id === candidate.native_input_id);
              const end = messages.findIndex((m) => m.id === candidate.terminal_message_id);
              return { id: candidate.terminal_message_id, outcome: messages[end].outcome, fields: candidate,
                prefix: JSON.stringify(messages.slice(start, end + 1)) };
            }
             if (messages.length !== 200 || messages.some((m) => m.id === successor.heldInput || hasWakeMarker(m)))
               throw new Error();
          }
          const inputId = successor ? successor.heldInput : fields.native_input_id;
          const index = successor ? -1 : messages.findIndex((m) => m.id === inputId);
          if (index < 0) {
            // Outside the page: the exact read (delivered history only) precedes a full newest page that
            // excludes the input, so every idle on that page ended a run after the input was delivered.
            // This proves the input drained; its own first idle is not identified.
             if (successor ? !inputId || successor.history.some((m) => m.id === inputId) :
                 drained267 ? messages.length !== 200 || messages.some(hasWakeMarker) :
                   !OUTSIDE_PAGE_HOSTS.has(owner.service.version))
               throw new Error();
            const exact = (await get(`/api/session/${encodeURIComponent(id)}/message/${encodeURIComponent(inputId)}`))?.data;
            const generation = exact?.metadata?.generation, deliveryId = exact?.metadata?.delivery_id;
            if (successor ? exact?.type !== "user" || exact.id !== inputId ||
                !matchesWakeNotice(exact.text, exact.metadata) ||
                !Number.isSafeInteger(generation) || generation < 1 ||
                inputId !== `msg_pallium_${binding.endpoint_id.slice(14)}_${generation}` : !exactAnchor(exact))
              throw new Error();
            messages = await readPage();
            if (messages.length !== 200 || messages.some((m) => m.id === inputId ||
                 (successor || drained267) && hasWakeMarker(m))) throw new Error();
             if (outside266 || drained267) {
              return { outside: true, evidence: { exact, page: messages },
                fields: { generation, delivery_id: deliveryId, native_input_id: inputId } };
            }
            const idle = messages.findIndex((m) => m.type === "idle");
            if (idle < 0 || !["succeeded", "failed", "interrupted"].includes(messages[idle].outcome)) throw new Error();
            const terminal = messages[idle];
            return { id: terminal.id, outcome: terminal.outcome, outside: true,
              fields: successor ? { generation, delivery_id: deliveryId, native_input_id: inputId,
                terminal_message_id: terminal.id } : undefined,
              prefix: JSON.stringify([exact, ...messages.slice(0, idle + 1)]) };
          }
          // Both bounds in this page: the input and its own first idle.
          const anchor = messages[index];
          if (!exactAnchor(anchor)) throw new Error();
          const following = messages.slice(index + 1), end = following.findIndex((m) => m.type === "idle");
          if (end < 0 || following.slice(0, end).some((m) => m.type === "user") ||
              !["succeeded", "failed", "interrupted"].includes(following[end].outcome)) throw new Error();
          return { id: following[end].id, outcome: following[end].outcome,
            prefix: JSON.stringify([anchor, ...following.slice(0, end + 1)]) };
        };
        const corroborate = async (selected) => {
          if (!valid()) throw new Error();
          const response = await ctx.session.context({ sessionID: id });
          const messages = Array.isArray(response) ? response : response?.data;
           if (selected.evidence) {
            if (!valid() || !Array.isArray(messages) || !usableStockContext(messages) ||
                messages.some((m) => m.id === selected.fields.native_input_id ||
                  m.metadata?.pallium_relay_wake === true)) throw new Error();
            const byId = new Map(messages.map((m, index) => [m.id, index]));
            if (byId.size !== messages.length) throw new Error();
            const { exact, page } = selected.evidence;
            let position = -1;
            for (const row of page) {
              const index = byId.get(row.id);
              if (index === undefined) continue;
              if (index <= position) throw new Error();
              position = index;
            }
            // An absent idle may be compacted out. A conflicting idle cannot be skipped.
            const idle = page.findIndex((row) => {
              if (row.type !== "idle") return false;
              if (!["succeeded", "failed", "interrupted"].includes(row.outcome)) throw new Error();
              const match = messages[byId.get(row.id)];
              if (!match) return false;
              if (match.type !== "idle" || match.outcome !== row.outcome) throw new Error();
              return true;
            });
            if (idle < 0) throw new Error();
            const terminal = page[idle], prefix = page.slice(0, idle + 1);
            return { ...selected, id: terminal.id, outcome: terminal.outcome,
              fields: { ...selected.fields, terminal_message_id: terminal.id },
              evidence: { exact, page: prefix }, prefix: JSON.stringify([exact, ...prefix]) };
          }
          const matches = Array.isArray(messages) && messages.filter((m) => m?.id === selected.id);
          if (!valid() || !matches || matches.length !== 1 || matches[0].type !== "idle" ||
              matches[0].outcome !== selected.outcome) throw new Error();
          if (!successor && messages.some((m) => m?.id === fields.native_input_id) &&
              wakeTerminalAfter(messages, wake, selected.outside === true) !== selected.id) throw new Error();
          if (successor && (!usableStockContext(messages) ||
              messages.some((m) => m.id === selected.fields.native_input_id))) throw new Error();
          return selected;
        };
        const selected = await corroborate(await proof());
        if (!valid()) return;
        if (!successor) {
          const response = await wakeRequest(id, item, "poll"), session = response?.session;
          if (!valid() || !sameWake(wake, response?.wake) || session?.runtime !== "opencode" ||
              session.session_ref !== id || session.container_ref !== binding.container_ref ||
              session.endpoint_id !== binding.endpoint_id || session.scope_generation !== binding.scope_generation ||
              session.state !== "recent" || session.destination_health !== "active") return;
        }
         if (drained267 && selected.outside) {
           const deliveryId = selected.fields.delivery_id;
           if (!validDelivery(deliveryId) || !valid()) return;
           // This is durable delivery state, independent of best-effort activation events.
           const trace = await pallium.relayRequest("GET", `/relay/messages/${encodeURIComponent(deliveryId)}/trace`,
             { limit: 1, as_of_sequence: 0 }, 2000, successor?.signal ?? item.abort.signal);
           const exact = Array.isArray(trace?.delivery_snapshots) &&
             trace.delivery_snapshots.filter((row) => row?.delivery_id === deliveryId);
           if (trace?.contract !== "relay-delivery-trace/v1" || exact?.length !== 1) throw new Error();
           const [delivery] = exact;
           if (delivery.state !== "delivered" || delivery.stored_state !== "delivered" || !delivery.delivered_at ||
               !Number.isInteger(delivery.attempts) || delivery.attempts < 1 ||
               delivery.recipient_runtime !== "opencode" || delivery.recipient_session_ref !== id ||
               delivery.recipient_endpoint_id !== binding.endpoint_id ||
               delivery.recipient_container_ref !== binding.container_ref) throw new Error();
         }
         await native();
         const second = await proof(!!successor && selected.outside);
         await native();
         const final = await corroborate(second);
         if (final.outside !== selected.outside || final.id !== selected.id ||
             final.outcome !== selected.outcome || final.prefix !== selected.prefix)
           throw new Error();
         if (!successor && !selected.outside) await native();
         await sameOwner();
        if (!valid()) return;
        // Backend commit fences backend authority; this is not an atomic cross-service snapshot.
        if (successor) {
          await successor.enroll(selected.fields, async () => {
            await native();
            if (selected.outside && (await corroborate(selected)).id !== selected.id) return false;
            await sameOwner();
            return valid();
          });
        } else if (repairAdmission) {
          await recordAdmission(id, item, wake, fields);
        } else {
          await wakeRequest(id, item, "terminal", { ...fields, terminal_message_id: selected.id });
        }
      } catch { log(successor ? "V2 stock successor proof unavailable; custody held" :
        "V2 stock history proof unavailable; custody held"); }
    };
    const runWake = async (id, item, wake) => {
      const signal = item?.abort.signal;
      if (!live(id, item, signal) || item.wakeBusy || !validInput(wake?.native_input_id) || !validDelivery(wake?.delivery_id) || !Number.isInteger(wake?.generation)) return;
      if (item.admissionWrite && !item.admissionWrite.finished && sameWakeIdentity(wake, item.admissionWrite.wake))
        return; // A rejected poll can clear wakeBusy before this exact write finishes.
      const fields = { generation: wake.generation, delivery_id: wake.delivery_id, native_input_id: wake.native_input_id };
      const endpointId = item.endpointId, scopeGeneration = item.scopeGeneration, container = scope(id), nativeLocation = wake.native_location;
      const flight = {};
      const current = () => live(id, item, signal) && item.wakeBusy === flight && item.endpointId === endpointId && item.scopeGeneration === scopeGeneration &&
        scope(id) === container && sameWake(item.wake, wake) && item.wake?.scope_generation === scopeGeneration &&
        sameLocation(item.wake?.native_location, nativeLocation) && sameLocation(nativeLocation, cwd);
      item.wakeBusy = flight;
      const witness = item.witness;
      const discardWitness = () => { if (item.witness === witness) item.witness = null; };
      const readbackOwner = async () => {
        if (!current()) return false;
        const session = await ctx.session.get({ sessionID: id });
        return current() && exactNativeSession(session, id, nativeLocation);
      };
      try {
        if (!await owned(id, item, signal) || !current()) { discardWitness(); return; }
        const history = rows(await ctx.session.context({ sessionID: id }));
        if (!await owned(id, item, signal) || !current()) { discardWitness(); return; }
        const observed = (messages) => messages.filter((m) => m?.id === fields.native_input_id).length === 1 &&
          messages.some((m) => m?.type === "user" && m.id === fields.native_input_id &&
          matchesWakeNotice(m.text, m.metadata) &&
          m.metadata.generation === fields.generation && m.metadata.delivery_id === fields.delivery_id);
        if (!observed(history)) {
          if (history.some((m) => m?.id === fields.native_input_id)) return;
          if (wake.admitted) {
            if (item.witness) await settleFreshWitness(id, item);
            else await settleStockHistory(id, item, wake, current, fields);
            return; // Never replay a missing admitted input.
          }
          // Relay orders an ordinary ACK against this grant: "skipped" means the delivery was
          // already ACKed and nothing was ever issued. A lost grant retries on the next poll.
          // Plugin and service ship together: without a grant, nothing is submitted.
          // Only this live item can know it never invoked the prompt after a grant.
          // A mark fences issue requests, but cannot supply that proof after item recreation.
          if (item.issueFence) return;
          let proof = item.issueProof;
          const binding = base(id, item);
          if (proof && (!sameWakeIdentity(proof.wake, wake) || proof.binding.container_ref !== binding.container_ref ||
              proof.binding.endpoint_id !== binding.endpoint_id)) proof = item.issueProof = null;
          // A newer scope or generation of this endpoint proves an older binding can never match.
          for (const [key, mark] of openMarks) if (mark.endpointId === endpointId && (mark.scopeGeneration < scopeGeneration ||
              mark.scopeGeneration === scopeGeneration && mark.generation < fields.generation)) openMarks.delete(key);
          const markKey = [endpointId, scopeGeneration, fields.generation, fields.delivery_id, fields.native_input_id].join("|");
          if (!proof && wake.unissued === true && !openMarks.has(markKey))
            proof = item.issueProof = { wake, binding, started: false, attempted: false, recoverable: false };
          if (!proof || proof.attempted || (proof.started && !proof.recoverable)) {
            await settleStockHistory(id, item, wake, current, fields);
            return;
          }
          const fence = item.issueFence = {};
          let authorized = false;
          try {
            if (proof.recoverable) {
              const mark = openMarks.get(markKey) ??
                { endpointId, scopeGeneration, generation: fields.generation, open: 0 };
              openMarks.set(markKey, mark);
              mark.open++;
              const retired = await wakeRequest(id, item, "issue", { ...fields, unsubmitted: true });
              if (retired?.issue === "skipped") {
                openMarks.delete(markKey);
                proof.recoverable = false;
                return;
              }
              const authorizing = retired?.issue === "granted" || retired?.issue === "legacy";
              if (!authorizing && retired?.issue !== "unreleased") return; // Unknown outcome: stays open.
              if (--mark.open === 0 && openMarks.get(markKey) === mark) openMarks.delete(markKey);
              // A marked authorization never falls through to another issue; it counts only as the
              // sole open marker (an earlier unknown one could still commit a release).
              if (authorizing) authorized = !openMarks.has(markKey);
              if (authorizing && !authorized) return;
            }
            if (!authorized) {
              if (!current() || item.issueProof !== proof || openMarks.has(markKey)) return;
              const firstIssue = !proof.started;
              if (firstIssue) {
                if (item.wake.unissued !== true) return;
                // Let already-running work finish before authorizing a fresh
                // prompt. The Relay writer still decides whether an ACK won.
                await ctx.session.wait({ sessionID: id });
                if (!current() || item.issueFence !== fence || !await owned(id, item, signal) ||
                    !current() || item.issueFence !== fence || item.wake.unissued !== true) return;
              }
              proof.started = true;
              let registrationRefused = false;
              const grant = await wakeRequest(id, item, "issue", fields, firstIssue ? (status, error) => {
                registrationRefused = status === 409 && error?.detail === "OpenCode registration is missing or stale";
              } : undefined);
              // This exact refusal is returned before the writer can grant.
              // Unknown outcomes still use the lost-grant proof below.
              if (registrationRefused) {
                if (live(id, item, signal) && item.issueProof === proof && item.issueFence === fence)
                  proof.started = false;
                return;
              }
              proof.recoverable = !grant || grant.issue === "granted" || grant.issue === "legacy" && !firstIssue;
              if (firstIssue && grant?.issue === "legacy") return;
              if (grant?.issue !== "granted" && grant?.issue !== "legacy") return;
            }
            if (!await owned(id, item, signal) || !current() ||
                item.issueProof !== proof || item.issueFence !== fence || openMarks.has(markKey)) return;
            proof.attempted = true; // Synchronously before the native call; never cleared.
            await ctx.session.prompt({ sessionID: id, id: fields.native_input_id, text: wakeText(fields.delivery_id), delivery: "queue",
              metadata: { pallium_relay_wake: true, generation: fields.generation, delivery_id: fields.delivery_id } });
          } finally { if (item.issueFence === fence) item.issueFence = null; }
        }
        if (!await owned(id, item, signal) || !current()) return;
        if (!observed(rows(await ctx.session.context({ sessionID: id })))) return;
        if (!wake.admitted) {
          if (!await readbackOwner() || !current()) return;
          await recordAdmission(id, item, wake, fields);
          return;
        }
        if (!await owned(id, item, signal) || !current()) return;
        await ctx.session.wait({ sessionID: id });
        if (!await owned(id, item, signal) || !current()) return;
        const after = rows(await ctx.session.context({ sessionID: id }));
        if (!await readbackOwner() || !current()) return;
        const terminalId = wakeTerminalAfter(after, fields);
        if (terminalId) await wakeRequest(id, item, "terminal", { ...fields, terminal_message_id: terminalId });
        else if (!after.some((message) => message?.id === fields.native_input_id))
          await settleStockHistory(id, item, wake, current, fields);
      } catch (error) { discardWitness(); log(`V2 wake deferred: ${String(error)}`); }
      finally { if (live(id, item, signal) && item.wakeBusy === flight) item.wakeBusy = false; }
    };
    const ownershipGuard = (signal, current, work, onLate) => ({
      signal,
      get valid() { return current(); },
      async waitNative(read) {
        // The native API doesn't cancel get(). Keep at most one outstanding
        // lookup per worker binding even after releasing its slot.
        if (work.lookup) throw new Error("OpenCode ownership lookup is still pending");
        const lookup = work.lookup = Promise.resolve(read());
        let timedOut = false;
        const clearLookup = () => {
          work.lookup = null;
          if (timedOut && current()) onLate?.();
        };
        void lookup.then(clearLookup, clearLookup);
        let timer, stop;
        try {
          const stopped = new Promise((_, reject) => {
            stop = () => reject(new Error("OpenCode ownership lookup stopped"));
            timer = setTimeout(() => { timedOut = true; stop(); }, pallium.HTTP_TIMEOUT_MS);
            signal.addEventListener("abort", stop, { once: true });
            if (signal.aborted) stop();
          });
          return await Promise.race([lookup, stopped]);
        } finally {
          clearTimeout(timer);
          signal.removeEventListener("abort", stop);
        }
      },
    });
    const poll = async (work) => {
      const { id, item, signal } = work;
      const witness = item.witness;
      const guard = ownershipGuard(signal, () => live(id, item, signal), work);
      try {
        const initial = scopeCurrent(id, item, signal);
        const ownership = await owned(id, item, signal, undefined, guard);
        if (!initial()) return;
        if (ownership === null) {
          if (item.witness === witness) item.witness = null;
          return true;
        }
        if (!ownership) { await detach(id, item); return; }
        const binding = await resolveScope(id, item, signal, false, guard);
        if (!binding?.current()) {
          if (initial()) return true;
          return;
        }
        const request = wakeResponseContext(id, item);
        // A response may outlive a concurrent admission write. Only a poll
        // started after that write finished can unlock terminal handling.
        const priorAdmission = item.admissionWrite?.finished ? item.admissionWrite : null;
        let registrationMissing = false;
        let status;
        let retryableBusy = false;
        let response = await wakeRequest(id, item, "poll", {}, (status, error) => {
          registrationMissing = status === 409 && error?.detail === "OpenCode registration is missing or stale";
          retryableBusy = status === 503 && error?.detail?.code === "relay_busy" && error.detail.retryable === true;
        }, { onHeaders: (value) => { status = value; } });
        if (!binding.current()) return;
        // Only an explicit registration conflict warrants another enrollment write.
        let applied = false;
        if (!response && registrationMissing) { response = await enroll(id, item, null, { nativeGuard: guard }); applied = !!response; }
        const stillOwned = await owned(id, item, signal, undefined, guard);
        if (!stillOwned || !binding.current() || !response) {
          if (item.witness === witness) item.witness = null;
          return retryableBusy || stillOwned === null || status == null || status >= 200 && status < 300;
        }
        if (applied ? item.wake !== response.wake : !applyWakeResponse(id, item, request, response, true)) return;
        const admission = item.admissionWrite;
        const overlapsAdmission = response.wake?.admitted && sameWakeIdentity(response.wake, admission?.wake) &&
          priorAdmission !== admission;
        if (!applied && !overlapsAdmission && response.wake && !response.wake.terminal &&
            sameLocation(response.wake.native_location, cwd))
          void runWake(id, item, response.wake);
        // Enrollment repairs authority; it does not look for the mail named by the hint.
        if (applied && response.wake === null) return "reenrolled";
      } catch (error) { if (live(id, item, signal)) log(`V2 poll deferred: ${String(error)}`); }
    };
    const drainPolls = () => {
      while (!disposed && polling < MAX_DISPATCH_POLLS && readyPolls.size) {
        const [binding] = readyPolls;
        readyPolls.delete(binding);
        if (!currentWakeBinding(binding)) continue;
        binding.inFlight = true;
        const wasHinted = binding.hinted;
        binding.hinted = false;
        polling++;
        void poll(binding).then((outcome) => {
          polling--;
          binding.inFlight = false;
          if (currentWakeBinding(binding)) {
            const recheck = outcome === "reenrolled";
            const needsRetry = outcome === true && (wasHinted || binding.hinted || activeWakes.has(binding));
            if (needsRetry || recheck && binding.rechecked) {
              binding.hinted ||= wasHinted || recheck;
              binding.retryAt = performance.now() + binding.delay;
              binding.delay = Math.min(binding.delay * 2, MAX_POLL_RETRY_MS);
              delayedPolls.add(binding);
            } else {
              binding.delay = POLL_MS;
              binding.retryAt = 0;
              binding.rechecked = recheck;
              binding.hinted ||= recheck;
              if (binding.hinted) readyPolls.add(binding);
            }
          }
          drainPolls();
        });
      }
    };
    const queuePoll = (binding) => {
      if (currentWakeBinding(binding) && !binding.inFlight && !delayedPolls.has(binding))
        readyPolls.add(binding);
    };
    const requestNaturalTurn = (id, item, inputId, relayBudget, discovery, claim, roleTurn = null, deadline) => {
      if (claim.response) return Promise.resolve(claim.response);
      if (claim.promise) return claim.promise;
      const pending = (async () => {
        const signal = item.abort.signal;
        const current = scopeCurrent(id, item, signal);
        if (!current()) return null;
        const container = scope(id);
        if (!container) return null;
        const maxChars = relayClaimBudget(relayBudget);
        const request = {
          runtime: "opencode", session_ref: id, container_ref: container, max_chars: maxChars,
          structural_work_refs: discovery.repositoryRef
            ? pallium.structuralWorkRefsPayload(container, discovery.structuralRefs, discovery.repositoryRef) : [],
        };
        claim.issuedAt = performance.now();
        const response = await pallium.relayRequest(
          "POST", "/relay/turn", request, pallium.HTTP_TIMEOUT_MS, signal, undefined, undefined, deadline,
        );
        claim.receivedAt = performance.now();
        if (!current()) return null;
        if (response?.session) {
          if (!remember(id, item, response.session)) return null;
          if (roleTurn) roleTurn.snapshot = pallium.relayNameSnapshot(response, id, scope(id));
          // remember() clears generation-scoped claims; restore this already
          // validated response for the input that made the exact request.
          if (!item.naturalClaims.has(inputId)) item.naturalClaims.set(inputId, claim);
          void enroll(id, item);
        }
        claim.response = response?.session
          ? (maxChars === 1 ? { ...response, deliveries: [] } : response)
          : null;
        return claim.response;
      })();
      claim.promise = pending;
      const clearPending = () => { if (claim.promise === pending) claim.promise = null; };
      void pending.then(clearPending, clearPending);
      return pending;
    };
    const receiptReady = (entry) => {
      if (entry.state !== "pending") return false;
      if (!entry.current() || entry.disabled || !entry.timing ||
          Math.max(performance.now(), entry.notBefore) + 500 >= entry.timing.deadline) {
        entry.state = "stopped";
        return false;
      }
      return performance.now() >= entry.notBefore;
    };
    const sendReceipt = async (entry, flight, binding) => {
      const current = () => entry.current() && entry.flight === flight && entry.state === "flight";
      if (!current()) return { delivery_id: entry.delivery.delivery_id, success: false };
      const [result] = await pallium.acknowledgeRelay([entry.delivery], entry.container, entry.signal, (_delivery, observation) => {
        if (!current()) return;
        if (observation.phase === "headers") {
          const due = relayAckNotBefore(observation.retryAfter, observation.at, entry.timing);
          if (due === null) entry.disabled = true;
          else entry.notBefore = Math.max(entry.notBefore, due);
        } else {
          entry.notBefore = Math.max(entry.notBefore, observation.at);
          if (observation.success) entry.state = "confirmed";
          else {
            const terminal = observation.status >= 400 && observation.status < 500 &&
              ![408, 429].includes(observation.status) && observation.error?.detail?.code !== "relay_busy";
            entry.state = terminal || entry.disabled ? "stopped" : "pending";
            receiptReady(entry); // Expiry/missing authority is a retained tombstone.
            if (entry.state === "pending" && currentWakeBinding(binding)) pendingReceipts.add(binding);
          }
        }
      });
      if (entry.flight === flight) entry.flight = null;
      return result;
    };
    const acknowledgeOrdinary = async (id, item, inputId, claim, deliveries, identity) => {
      const binding = item.wakeBinding;
      claim.receipts ||= new Map();
      // Reserve the entire rendered subset before yielding, including later
      // entries in this legacy sequential initial ACK batch.
      const entries = deliveries.map((delivery) => {
        let entry = claim.receipts.get(delivery.delivery_id);
        if (entry) return { entry };
        const token = delivery.claim_token, attempt = delivery.attempts, signal = item.abort.signal;
        const binding = base(id, item), response = claim.response, flight = {};
        entry = { delivery, container: identity.container, signal, state: "flight", flight,
          timing: relayReceiptTiming(delivery, claim.issuedAt, claim.receivedAt), notBefore: -Infinity, disabled: false };
        entry.current = () => identity.current() && live(id, item, signal) &&
          Object.entries(binding).every(([key, value]) => base(id, item)[key] === value) &&
          item.naturalClaims.get(inputId) === claim && claim.response === response &&
          claim.receipts.get(delivery.delivery_id) === entry && response?.deliveries?.includes(delivery) &&
          delivery.claim_token === token && delivery.attempts === attempt;
        claim.receipts.set(delivery.delivery_id, entry);
        return { entry, flight };
      });
      const results = [];
      for (const { entry, flight } of entries) {
        results.push(flight ? await sendReceipt(entry, flight, binding) :
          { delivery_id: entry.delivery.delivery_id, success: entry.current() && entry.state === "confirmed" });
      }
      return results;
    };
    const maintainReceipts = async (binding) => {
      const { id, item } = binding;
      if (!currentWakeBinding(binding) || item.ackMaintenanceFlight) return;
      const flight = {}, signal = item.abort.signal;
      item.ackMaintenanceFlight = flight; // BEFORE selection or native ownership.
      const current = () => live(id, item, signal) && item.ackMaintenanceFlight === flight;
      try {
        const entries = [...item.naturalClaims.values()].flatMap((claim) => [...(claim.receipts?.values() || [])]);
        const start = entries.indexOf(item.ackCursor) + 1;
        for (let n = 0; n < entries.length; n++) {
          const entry = entries[(start + n) % entries.length];
          if (!receiptReady(entry)) continue;
          item.ackCursor = entry;
          if (!await owned(id, item, signal) || !current() || !receiptReady(entry)) return;
          const receiptFlight = {};
          // No await between the full-slot/authority recheck and dispatch.
          entry.flight = receiptFlight;
          entry.state = "flight";
          await sendReceipt(entry, receiptFlight, binding);
          return;
        }
        if (!entries.some((entry) => entry.state === "pending")) pendingReceipts.delete(binding);
      } catch (error) { if (current()) log(`V2 receipt maintenance deferred: ${String(error)}`); }
      finally { if (current()) item.ackMaintenanceFlight = null; }
    };
    const ensureNaturalTurn = (id, item, inputId, promptText, relayBudget, discovery, deadline) => {
      const inputHash = createHash("sha256").update(String(promptText || "")).digest("hex");
      const existing = item.naturalClaims.get(inputId);
      if (existing) return existing.inputHash === inputHash ? existing : null;
      const roleTurn = { inputHash, snapshot: { relay_name: null, relay_attribution_state: "unavailable" } };
      const claim = { inputHash, acked: false, response: null, promise: null };
      item.roleTurns.set(inputId, roleTurn);
      item.naturalClaims.set(inputId, claim);
      void requestNaturalTurn(id, item, inputId, relayBudget, discovery, claim, roleTurn, deadline);
      return claim;
    };
    const ingestAssistant = async (id) => {
      const token = { valid: true };
      let pending = assistantChecks.get(id);
      if (!pending) assistantChecks.set(id, pending = new Set());
      pending.add(token);
      let item;
      try {
        const original = sessions.get(id);
        const current = original ? scopeCurrent(id, original) : () => !disposed && token.valid;
        if (!await owned(id, original, undefined, token) || !current() || disposed || !token.valid) return;
        item = state(id);
      } finally {
        token.valid = false;
        pending.delete(token);
        if (!pending.size && assistantChecks.get(id) === pending) assistantChecks.delete(id);
      }
      const signal = item?.abort.signal;
      const captures = item?.captures;
      const reserved = [];
      try {
        const initial = scopeCurrent(id, item, signal);
        if (!initial()) return;
        const messages = rows(await ctx.session.context({ sessionID: id }));
        if (!initial() || !await owned(id, item, signal) || !initial()) return;
        const identity = await resolveIdentity(id, item, signal);
        if (!identity?.current()) return;
        const { actor, container, current } = identity;
        let boundary = -1;
        for (let end = 0; end < messages.length; end++) {
          if (messages[end]?.type !== "idle") continue;
          const segment = messages.slice(boundary + 1, end);
          boundary = end;
          const users = segment.filter((message) => message?.type === "user");
          const assistants = segment.filter((message) => message?.type === "assistant");
          if (users.length !== 1 || !validInput(users[0]?.id) || !assistants.length || assistants.some((message) =>
            !validInput(message.id) || !Number.isFinite(message.time?.completed))) continue;
          const roleTurn = item.roleTurns.get(users[0].id);
          if (!roleTurn) continue;
          const segmentTurn = pallium.extractV2AssistantTurn(segment);
          if (!segmentTurn?.assistant_text || segmentTurn.assistant_text.length > MAX_HISTORY) continue;
          for (const assistant of assistants) {
            const sourceId = pallium.ocNativeMessageSourceId("assistant", id, assistant.id);
            if (!sourceId || sourceId === item.lastAssistant || item.completedCaptures.has(sourceId) || captures.has(sourceId)) continue;
            const turn = pallium.extractV2AssistantTurn([assistant]);
            if (!turn?.assistant_text || turn.assistant_text.length > MAX_HISTORY) continue;
            const workTrace = pallium.buildWorkTraceMetadata(segmentTurn);
            const metadata = { ...pallium.buildWorkRefsMetadata(cwd), ...(workTrace ? { agent_work_trace_turn: workTrace, cwd } : {}) };
            captures.add(sourceId);
            reserved.push(sourceId);
            const response = await pallium.palliumRequest("POST", "/items", [{
              source_type: pallium.SOURCE_TYPE, source_id: sourceId, content_type: "text/plain",
              content: turn.assistant_text, role: "assistant", agent_ref: pallium.AGENT_REF,
              container_ref: container, thread_ref: id, actor_ref: actor,
              visibility: "private", artifact_kind: "message", source_turn_id: users[0].id,
              relay_name: roleTurn.snapshot.relay_name,
              relay_attribution_state: roleTurn.snapshot.relay_attribution_state,
              ...(Object.keys(metadata).length ? { metadata } : {}),
            }], signal);
            if (Array.isArray(response) && response.length === 1 && typeof response[0]?.source_item_id === "string" &&
                response[0].source_item_id.trim() && current() && await owned(id, item, signal) && current()) {
              item.completedCaptures.add(sourceId);
              item.lastAssistant = sourceId;
            }
            if (!current()) return;
          }
        }
      } catch (error) { log(`V2 assistant ingest failed: ${String(error)}`); }
      finally { for (const sourceId of reserved) captures.delete(sourceId); }
    };

    registrations.push(await ctx.session.hook("prompt", async (event) => {
      try {
      const id = event?.sessionID;
      if (!id || !validInput(event.messageID) || disposed) return;
      const item = state(id);
      const signal = item.abort.signal;
      // Reserve before any await: delayed enrollment/history retries must never
      // retrofit a prompt first observed without a known promoted generation.
      const ordinary = event.metadata?.pallium_relay_wake !== true && typeof event.prompt?.text === "string" &&
        !isWakeNotice(event.prompt.text) && pallium.stripIdeContext(event.prompt.text).trim() &&
        !pallium.stripIdeContext(event.prompt.text).startsWith("/");
      if (ordinary) {
        const fresh = !item.roleTurns.has(event.messageID) && !item.naturalClaims.has(event.messageID) && !item.seen.has(event.messageID);
        if (fresh) item.roleTurns.set(event.messageID, null);
        item.witness = null;
        const wake = item.wake;
        if (fresh && freshWitnessEnabled && live(id, item, signal) && item.endpointId && Number.isInteger(item.scopeGeneration) &&
            wake?.admitted === true && wake.terminal === false && validInput(wake.native_input_id) && validDelivery(wake.delivery_id) &&
            Number.isInteger(wake.generation) && wake.generation >= 1 && wake.scope_generation === item.scopeGeneration &&
            sameLocation(wake.native_location, cwd) && wake.native_input_id !== event.messageID)
          item.witness = { signal, binding: Object.freeze(base(id, item)), wake: Object.freeze({ ...wake }),
            inputId: event.messageID, inputHash: createHash("sha256").update(event.prompt.text).digest("hex"), promoted: false };
      }
      const firstWitness = item.witness;
      const initial = scopeCurrent(id, item, signal);
      if (!await owned(id, item, signal) || !initial()) {
        if (item.witness === firstWitness) item.witness = null;
        return;
      }
      let resolved = null;
      if (matchesWakeNotice(event.prompt?.text, event.metadata)) {
        if (!item.endpointId) {
          resolved = await resolveScope(id, item, signal, true);
          if (!resolved?.current()) return;
          await restore(id, resolved);
        }
        return; // Current or stale, a wake notice is not the user's text: it pins and captures nothing.
      }
      if (isExactWakeNotice(event.prompt?.text)) return;
      const content = pallium.stripIdeContext(event.prompt?.text || "");
      const captures = item.captures;
      if (!content || content.startsWith("/") || item.seen.has(event.messageID) || captures.has(event.messageID)) return;
      captures.add(event.messageID);
      try {
      const identity = await resolveIdentity(id, item, signal, true, resolved);
      if (!identity?.current()) return;
      const { actor, container, repositoryRef } = identity;
      pallium.pinContainer(id, container, undefined, actor);
      if (pallium.getPinnedContainer(id) && pallium.getPinnedContainer(id) !== container ||
          pallium.getPinnedActor(id) && pallium.getPinnedActor(id) !== actor) return;
      const bound = scopeCurrent(id, item, signal);
      const actorPin = pallium.getPinnedActor(id);
      const current = () => bound() && pallium.getPinnedActor(id) === actorPin;
      const discovery = { ...pallium.discoverWorkRefs(cwd), repositoryRef };
      const scopeText = pallium.formatInjection([], container, BUDGET, id, actor, pallium.AGENT_REF, "private", null,
        pallium.injectedWorkRef(discovery));
      const deadline = ordinary ? performance.now() + pallium.HTTP_TIMEOUT_MS : undefined;
      const claim = event.metadata?.pallium_relay_wake === true ? null :
        ensureNaturalTurn(id, item, event.messageID, content, relayRenderBudget(scopeText), discovery, deadline);
      if (claim) await claim.promise;
      if (!current() || !await owned(id, item, signal) || !current()) return;
      const roleTurn = item.roleTurns.get(event.messageID);
      if (roleTurn?.inputHash !== createHash("sha256").update(content).digest("hex")) return;
      const roleSnapshot = roleTurn?.snapshot || { relay_name: null, relay_attribution_state: "unavailable" };
      const request = {
        source_type: pallium.SOURCE_TYPE, source_id: pallium.ocNativeMessageSourceId("user", id, event.messageID), content_type: "text/plain",
        content, role: "user", agent_ref: pallium.AGENT_REF, container_ref: container,
        thread_ref: id, actor_ref: actor, visibility: "private", artifact_kind: "message",
        source_turn_id: roleTurn ? event.messageID : undefined,
        relay_name: roleSnapshot.relay_name, relay_attribution_state: roleSnapshot.relay_attribution_state,
        query_text: content.slice(0, 500), query_limit: 5, query_actor_ref: actor,
        query_trigger_origin: "user_prompt_submit", metadata: pallium.buildWorkRefsMetadata(cwd, event.metadata?.pallium_work_refs, discovery),
      };
      const markIssued = () => item.seen.add(event.messageID); // A locally skipped write must stay retryable.
      if (!ordinary) markIssued();
      const response = await pallium.palliumRequest("POST", "/item-and-query", request, signal, deadline, current, markIssued);
      if (!current() || !await owned(id, item, signal) || !current()) return;
      if (!response) item.seen.delete(event.messageID);
      const text = pallium.formatInjection(response?.injectable_blocks || [], container, BUDGET, id, actor, pallium.AGENT_REF, "private", response?.source_item_id);
      if (text) item.memory = { inputId: event.messageID, text };
      } finally { captures.delete(event.messageID); } // Only this attempt's original Set, never a successor's.
      } catch (error) { log(`V2 user ingest failed: ${String(error)}`); }
    }));

    registrations.push(await ctx.session.hook("context", async (event) => {
      let wake = false, guard, firstLookup;
      try {
      if (disposed || !event?.sessionID || !Array.isArray(event.messages)) return;
      const id = event.sessionID;
      const user = currentUser(event.messages);
      if (!user) return;
      const item = state(id);
      const signal = item.abort.signal;
      const deadline = performance.now() + 120000, marked = internal(user);
      const lastToolResult = () => {
        for (let i = event.messages.length - 1; i >= 0 && event.messages[i] !== user; i--) {
          const message = event.messages[i];
          if (message?.role !== "tool" || !Array.isArray(message.content)) continue;
          const part = message.content.findLast(p => p?.type === "tool-result");
          if (part) return part;
        }
      };
      const entryClaim = marked && item.attachedWake;
      const tool = entryClaim && lastToolResult();
      const callId = tool?.id, result = tool?.result;
      const reservedWake = () => internal(user) && item.wake?.native_input_id === user.id &&
        item.wake.generation === user.metadata.generation && item.wake.delivery_id === user.metadata.delivery_id &&
        sameLocation(item.wake.native_location, cwd);
      wake = reservedWake();
      // A provisional marker gets bounded work, never claim/retry authority.
      if (marked) {
        guard = wakeContextGuard(id, item, user, event, deadline);
        if (wake) guard.bind();
      }
      const wait = (promise) => guard ? guard.wait(promise) : promise;
      const initial = scopeCurrent(id, item, signal);
      if (!await wait(owned(id, item, signal, undefined, guard)) || !initial()) {
        if (wake && !live(id, item, signal)) throw new Error("Pallium internal wake owner retired");
        return;
      }
      const identity = await wait(resolveIdentity(id, item, signal, true, null, guard));
      if (!identity?.current()) {
        if (wake) throw new Error("Pallium internal wake scope retired");
        return;
      }
      const { actor, container, repositoryRef, current } = identity;
      const discovery = { ...pallium.discoverWorkRefs(cwd), repositoryRef };
      const scopeText = pallium.formatInjection([], container, BUDGET, id,
        actor, pallium.AGENT_REF, "private", null, pallium.injectedWorkRef(discovery));
      const relayBudget = relayRenderBudget(scopeText);
      const maxChars = relayClaimBudget(relayBudget);
      if (marked && !item.endpointId) await wait(restore(id, identity, guard));
      if (!current()) {
        if (wake) throw new Error("Pallium internal wake owner retired");
        return;
      }
      wake = reservedWake();
      if (wake) {
        if (!marked) throw new Error("Pallium internal wake input changed");
        guard.bind(); // Same entry deadline; now freeze the restored exact binding.
      }
      let response, recovery, pendingRestore, admissionReread = false, unadmittedAtSend = false;
      if (wake) {
        if (maxChars === 1) throw new Error("Pallium internal wake has no Relay output budget");
        const binding = Object.freeze(base(id, item)), known = Object.freeze({ ...item.wake });
        const fields = Object.freeze({
          generation: user.metadata.generation, delivery_id: user.metadata.delivery_id,
          native_input_id: user.id, max_chars: maxChars, max_messages: 3,
        });
        const bound = () => current() && live(id, item, signal) &&
          Object.entries(binding).every(([key, value]) => base(id, item)[key] === value);
        const proof = () => bound() && known.admitted === true && known.terminal === false &&
          sameWake(known, item.wake) && currentUser(event.messages) === user && internal(user) &&
          user.id === fields.native_input_id && user.metadata.generation === fields.generation &&
          user.metadata.delivery_id === fields.delivery_id;
        const sessionMatches = (session) => session?.runtime === "opencode" &&
          session.session_ref === id && session.container_ref === binding.container_ref &&
          session.endpoint_id === binding.endpoint_id && Number.isInteger(session.scope_generation) &&
          session.state === "recent" && session.destination_health === "active";
        const confirmed = item.confirmedWake;
        const matches = (record) => guard.valid && bound() && record && record.signal === signal &&
           Object.entries(record.binding).every(([key, value]) => binding[key] === value) &&
           sameWakeIdentity(record.wake, item.wake) &&
           currentUser(event.messages) === user && internal(user);
        const matchingConfirmation = () => matches(confirmed);
        // An exact poll can confirm admission after the context hook confirmed the ACK.
        const continuationProof = () => matchingConfirmation() && (confirmed.wake.admitted === true ||
          confirmed.fromAck === true && confirmed.wake.admitted === false && item.wake.admitted === true);
        const pendingAck = () => matchingConfirmation() && confirmed.fromAck === true && confirmed.wake.admitted === false;
        // A tool result proves progress, not ACK success. Only Relay can restore the delivered attempt.
        const attached = item.attachedWake;
        const toolRestore = attached && lastToolResult() && !continuationProof();
        const canRestore = toolRestore ? () => item.attachedWake === attached && matches(attached) && lastToolResult() &&
          (!item.confirmedWake || item.confirmedWake.attempt === attached.attempt) : pendingAck;
        const unavailable = (seen) => !seen.headers ||
          seen.status === 503 && (!seen.errorSeen || seen.error?.detail?.retryable === true);
        const observe = () => {
          const seen = {};
          seen.onHttpError = (status, error) => { seen.status = status; seen.errorSeen = true; seen.error = error; };
          seen.request = { ...guard.request(),
            onHeaders: (status, retryAfter) => {
              seen.headers = true;
              seen.status = status;
              seen.retryAfter = retryAfter;
              seen.receivedAt = performance.now();
             },
             onTransportError: () => { seen.transportFailed = true; } };
          return seen;
        };
        let outage = false, enrollmentUsed = false;
        const first = item.firstWakeContext;
        let canRetryFirst = false;
        if (!matchingConfirmation() && first) {
          if (first.inFlight) throw new Error("Pallium first wake context already in flight");
          if (first.retryAvailable) {
            canRetryFirst = true;
            first.retryAvailable = false;
            first.inFlight = true;
            firstLookup = first;
          }
        }
        for (;;) {
          if ((toolRestore || pendingRestore) && !canRestore()) throw new Error("Pallium internal wake continuation recovery refused");
          const pendingAtSend = !outage && !recovery && pendingAck() && item.wake.admitted === false;
          unadmittedAtSend = !outage && !recovery && item.wake.admitted === false;
          const seen = observe();
          response = await wait(wakeRequest(id, item, "context", fields, seen.onHttpError, seen.request));
          const starting = seen.status === 503 && seen.error?.error === "service not initialized" &&
            Object.keys(seen.error).length === 1;
          const registrationMissing = seen.status === 409 && seen.error?.detail === "OpenCode registration is missing or stale";
          // A direct 409 retains the existing single guarded enrollment. A retry never starts one.
          if (pendingRestore || toolRestore && !registrationMissing || pendingAtSend && seen.transportFailed) {
            const attempt = toolRestore ? attached.attempt : confirmed.attempt;
            // Admission can finish independently after Relay took this snapshot. Never attach it.
            if (toolRestore && entryClaim === attached && typeof callId === "string" && callId.trim() &&
                result !== undefined && !confirmed && !pendingRestore && !recovery && !outage &&
                known.admitted === false && attached.wake.admitted === false &&
                restoredWakeContext(id, item, user, response, attempt, false)) {
              const currentTool = () => item.attachedWake === attached && matches(attached) && !item.confirmedWake &&
                lastToolResult() === tool && tool.id === callId && tool.result === result;
              if (!currentTool()) throw new Error("Pallium internal wake continuation recovery refused");
              response = null;
              await guard.pause();
              if (!currentTool() || !await wait(owned(id, item, signal, undefined, guard, true)) || !currentTool())
                throw new Error("Pallium internal wake continuation recovery refused");
              admissionReread = true;
              response = await wait(wakeRequest(id, item, "context", fields, undefined, guard.request()));
              pendingRestore = () => currentTool() && restoredWakeContext(id, item, user, response, attempt);
              if (!pendingRestore()) throw new Error("Pallium internal wake continuation recovery refused");
              break;
            }
            pendingRestore ??= () => canRestore() && (restoredWakeContext(id, item, user, response, attempt) ||
              pendingAck() && item.wake.admitted === false && restoredWakeContext(id, item, user, response, attempt, false));
            if (response && pendingRestore()) break;
            const busy = seen.status === 503 && seen.error?.detail?.code === "relay_busy" && seen.error.detail.retryable === true;
            const retry = toolRestore ? !seen.headers || busy || starting : seen.transportFailed;
            const due = busy ? relayAckNotBefore(seen.retryAfter, seen.receivedAt, null) : 0;
            if (response || !retry || !canRestore() || due === null || due >= deadline)
              throw new Error("Pallium internal wake continuation recovery refused");
            await guard.pause(Math.max(POLL_MS, Math.ceil(due - performance.now())));
            if (!canRestore() || !await wait(owned(id, item, signal, undefined, guard)) || !canRestore())
              throw new Error("Pallium internal wake continuation recovery refused");
            continue;
          }
          if (response) {
            const earlyRestore = !outage && !recovery && known.admitted === false && item.wake?.admitted === false &&
              matchingConfirmation() && confirmed.fromAck && confirmed.wake.admitted === false &&
              restoredWakeContext(id, item, user, response, confirmed.attempt, false);
            if (response.restored && !earlyRestore &&
                !restoredWakeContext(id, item, user, response, matchingConfirmation() ? confirmed.attempt : undefined))
              throw new Error(`Pallium internal wake restored authority refused (delivery_id=${fields.delivery_id})`);
            if ((outage || continuationProof()) && (!continuationProof() ||
                !restoredWakeContext(id, item, user, response, confirmed.attempt)))
              throw new Error("Pallium internal wake continuation recovery refused");
            break;
          }
          if (canRetryFirst && seen.headers && seen.status === 503 && seen.errorSeen &&
              seen.error?.detail?.code === "relay_busy" && seen.error.detail.retryable === true) {
            const retryCurrent = () => guard.valid && bound() && item.firstWakeContext === first &&
              !item.wake.terminal && !item.confirmedWake;
            const due = relayAckNotBefore(seen.retryAfter, seen.receivedAt, null);
            if (!Number.isFinite(due))
              throw new Error("Pallium first wake context retry refused");
            do {
              const delay = due - performance.now();
              if (delay >= guard.remaining() || !retryCurrent())
                throw new Error("Pallium first wake context retry refused");
              if (delay > 0) await guard.pause(Math.ceil(delay));
              if (!retryCurrent() || !await wait(owned(id, item, signal, undefined, guard)) || !retryCurrent())
                throw new Error("Pallium first wake context retry refused");
            } while (performance.now() < due);
            unadmittedAtSend = item.wake.admitted === false;
            response = await wait(wakeRequest(id, item, "context", { ...binding, ...fields, require_unclaimed: true },
              undefined, guard.request()));
            const anchor = response?.deliveries?.[0], admitted = response?.wake?.admitted;
            if (!retryCurrent() || typeof admitted !== "boolean" || item.wake.admitted && !admitted ||
                response?.wake?.terminal !== false || !wakeContextMatches(id, item, user, response, admitted) ||
                response.restored !== false || anchor?.state !== "claimed" || anchor.attempts !== 1 ||
                typeof anchor.claim_token !== "string" || !anchor.claim_token.trim() || anchor.claim_token.length > 128)
              throw new Error("Pallium first wake context retry refused");
            break;
          }
          canRetryFirst = false;
          if (registrationMissing && !enrollmentUsed && (outage ? continuationProof() : proof())) {
            enrollmentUsed = true;
            const enrollment = observe();
            const directContinuation = !outage && continuationProof();
            let equivalent = false, directFallback = false;
            const overlappingPoll = (request) => directContinuation &&
              request.revision !== item.wakeRevision && item.pollRevision === item.wakeRevision &&
              continuationProof();
            recovery = { guard, request: enrollment.request, onHttpError: enrollment.onHttpError,
              current: () => guard.valid && (outage ? continuationProof() : proof() &&
                (!directFallback || continuationProof())),
              accept: (request, result) => {
                enrollment.valueSeen = result != null;
                if (!guard.valid || !bound() || request.signal !== signal) return false;
                if (!enrollment.valueSeen) {
                  // Capture the overlap before enrollment resolves, not when the hook resumes.
                  directFallback = enrollment.status === 503 && enrollment.errorSeen &&
                    enrollment.error?.detail?.code === "relay_busy" && enrollment.error.detail.retryable === true &&
                    overlappingPoll(request);
                  return false;
                }
                if (!sessionMatches(result?.session)) return false;
                // Preserve lifetime retirement ahead of opaque revision checks.
                if (result.session.scope_generation > binding.scope_generation) return true;
                const matches = result.session.scope_generation === binding.scope_generation &&
                  (outage ? sameWakeIdentity(confirmed.wake, result.wake) && result.wake.admitted === true : sameWake(known, result.wake));
                if (!matches || !recovery.current() || item.witness && !sameWake(item.witness.wake, item.wake)) return false;
                if (request.revision !== item.wakeRevision) {
                  directFallback = overlappingPoll(request);
                  equivalent = directFallback || outage && item.wakeRegistration === item.wakeRevision;
                  return false; // Never adopt an obsolete enrollment response.
                }
                return true;
              } };
            const restored = await wait(enroll(id, item, recovery));
            if (!restored && !equivalent) {
              if (!directFallback && (!outage || !continuationProof() || enrollment.valueSeen || !unavailable(enrollment)))
                throw new Error("Pallium internal wake registration recovery refused");
              await guard.pause();
            }
            if (!recovery.current() || !await wait(owned(id, item, signal, undefined, guard)) || !recovery.current())
              throw new Error("Pallium internal wake registration recovery refused");
            continue;
          }
          if ((!unavailable(seen) && !starting) || !continuationProof())
            throw new Error(`Pallium wake context lookup did not return a usable result (delivery_id=${fields.delivery_id})`);
          outage = true;
          await guard.pause();
          if (!continuationProof() || !await wait(owned(id, item, signal, undefined, guard)) || !continuationProof())
            throw new Error("Pallium internal wake continuation recovery refused");
        }
        if (recovery && (!recovery.current() || !sessionMatches(response?.session) ||
            response.session.scope_generation !== binding.scope_generation ||
            !(outage ? sameWakeIdentity(confirmed.wake, response.wake) : sameWake(known, response.wake))))
          throw new Error("Pallium internal wake registration recovery refused");
        if (response?.deliveries?.[0]?.delivery_id !== user.metadata.delivery_id)
          throw new Error(`Pallium wake context response has no matching delivery (delivery_id=${fields.delivery_id})`);
      } else if (!marked && !isExactWakeNotice(user.content?.[0]?.text)) {
        // The prompt hook freezes the role snapshot at source time and owns the
        // first Relay turn claim. Context may recover deliveries later, but
        // never writes that later identity into an existing role snapshot.
        let claim = item.naturalClaims.get(user.id);
        if (!claim) {
          claim = { inputHash: null, acked: false, response: null, promise: null };
          item.naturalClaims.set(user.id, claim);
        }
        response = await requestNaturalTurn(id, item, user.id, relayBudget, discovery, claim);
      }
      // Unproven marker inputs remain fail-open but cannot register or claim.
      // This also fences an overtaken real wake without treating a forged marker
      // as authority to abort somebody's ordinary work.
      if (!current() || !await wait(owned(id, item, signal, undefined, guard, admissionReread)) || !current() || recovery && !recovery.current()) {
        if (wake) throw new Error("Pallium internal wake owner retired");
        return;
      }
      if (pendingRestore && !pendingRestore()) throw new Error("Pallium internal wake continuation recovery refused");
      const deliveries = response?.deliveries || [];
      const claim = item.naturalClaims.get(user.id);
      const continuation = response?.restored || (!wake && claim?.acked);
      let rendered = { text: "", deliveries: [] };
      if (!continuation && maxChars !== 1) {
        const eligible = response?.has_more === true && Number.isInteger(response.remaining_count)
          ? Math.max(0, response.remaining_count) : 0;
        rendered = pallium.formatRelay(deliveries, relayBudget, eligible);
        let omitted = 0;
        while (omitted < deliveries.length - rendered.deliveries.length) {
          omitted = deliveries.length - rendered.deliveries.length;
          rendered = pallium.formatRelay(deliveries, relayBudget, eligible + omitted);
        }
      }
      const formatted = continuation && maxChars !== 1
        ? pallium.formatRelayContinuation(deliveries, relayBudget)
        : rendered.text;
      if (wake && (!formatted || (!continuation && rendered.deliveries[0]?.delivery_id !== user.metadata.delivery_id)))
        throw new Error("Pallium internal wake has no model-bound Relay context");
      const memory = !formatted && !wake && item.memory?.inputId === user.id ? item.memory.text : scopeText;
      const text = [formatted, memory].filter(Boolean).join("\n\n");
      if (!text) return;
      if (guard) guard.remaining();
      user.content = [...(user.content || []), { type: "text", text: `\n\n<system-reminder>\n${text}\n</system-reminder>` }];
      const anchor = deliveries[0];
      // A poll may admit this same wake after Relay returned its claim snapshot.
      const matchesClaim = () => wakeContextMatches(id, item, user, response) ||
        unadmittedAtSend && wakeContextMatches(id, item, user, response, false) &&
        (item.wake.admitted === false || anchor.state === "claimed" &&
          typeof anchor.claim_token === "string" && anchor.claim_token.trim());
      const confirm = (delivery, fromAck = false) => {
        if (!guard.valid || !current() || delivery !== anchor) return;
        if (!(fromAck && response.restored === false ? matchesClaim() : wakeContextMatches(id, item, user, response))) return;
        // Only wake rotation may clear confirmation for a different identity.
        const previous = item.confirmedWake;
        if (previous && (!sameWakeIdentity(previous.wake, response.wake) ||
            previous.attempt !== delivery.attempts || previous.wake.admitted && !response.wake.admitted)) return;
        item.confirmedWake = { signal, binding: base(id, item),
          wake: Object.fromEntries(["generation", "delivery_id", "native_input_id", "scope_generation",
            "native_location", "admitted", "terminal"].map((key) => [key, response.wake[key]])),
          attempt: delivery.attempts, fromAck };
      };
      if (wake && response.restored === true && deliveries[0]?.state === "delivered") confirm(deliveries[0]);
      if (!continuation && rendered.deliveries.length) {
        if (wake && response.restored === false && anchor === rendered.deliveries[0] && anchor.state === "claimed" &&
            typeof anchor.claim_token === "string" && anchor.claim_token.trim() && !item.attachedWake &&
            matchesClaim()) {
          item.attachedWake = { signal, binding: base(id, item), wake: response.wake, attempt: anchor.attempts };
        }
        const results = wake ? await pallium.acknowledgeRelay(rendered.deliveries, container, signal) :
          await acknowledgeOrdinary(id, item, user.id, claim, rendered.deliveries, identity);
        if (!current()) return;
        if (wake && results.some((result) => result.success && result.delivery_id === deliveries[0]?.delivery_id)) confirm(deliveries[0], true);
        if (!wake && claim && results.every((result) => result.success)) claim.acked = true;
      }
      } catch (error) {
        if (wake || guard && !guard.valid) throw error;
        log(`V2 ordinary context failed: ${String(error)}`);
      } finally {
        if (firstLookup) firstLookup.inFlight = false;
        guard?.close();
      }
    }));

    registrations.push(await ctx.session.hook("compaction", async (event) => {
      const item = sessions.get(event?.sessionID);
      if (item) item.witness = null;
      if (event?.sessionID) await ingestAssistant(event.sessionID);
    }));

    const restore = async (id, resolved = null, guard) => {
      const item = state(id);
      const signal = item?.abort.signal;
      try {
      const binding = resolved || await resolveScope(id, item, signal, false, guard);
      if (!binding?.current()) return;
      const listed = await pallium.relayRequest("GET", "/relay/sessions", {
        runtime: "opencode", session_ref: id, container_ref: binding.container, include_inactive: false,
      }, guard ? Math.min(pallium.HTTP_TIMEOUT_MS, guard.remaining()) : pallium.HTTP_TIMEOUT_MS,
      guard?.signal ?? signal);
      if (!binding.current() || !await owned(id, item, signal, undefined, guard) || !binding.current()) return;
      const session = (Array.isArray(listed) ? listed : []).find((entry) => entry?.session_ref === id);
      if (guard) guard.remaining();
      if (remember(id, item, session)) await enroll(id, item, guard ? {
        guard, current: () => guard.valid, accept: () => guard.valid, request: guard.request(),
      } : null);
      } catch (error) { if (live(id, item, signal)) log(`V2 restore deferred: ${String(error)}`); }
    };
    const events = (async () => {
      try {
        for await (const event of ctx.event.subscribe({ signal: abort.signal })) {
          if (disposed || !event?.data?.sessionID) continue;
          const id = event.data.sessionID;
          // Cancel known proof BEFORE filtering a move's new location. This does
          // not broaden the existing detach/claim/close authority below.
          if (["session.deleted", "session.archived", "session.moved", "session.revert.staged", "session.revert.cleared", "session.revert.committed"].includes(event.type) ||
              event.type?.startsWith("session.compaction.") ||
              event.type === "session.execution.interrupted" && event.data.reason === "shutdown") {
            const item = sessions.get(id);
            if (item) {
              item.witness = null;
              if (item.successorProof || event.type === "session.moved") {
                // Revoke overlapping enrollments even after the cancelled proof releases its slot.
                // Ordinary wake revisions can advance without invalidating a current wait token.
                item.enrollmentInvalidation = {};
                item.successorProof?.cancel();
              }
            }
          }
          if (event.location?.directory && !sameLocation(event.location.directory, cwd)) continue;
          if (event.type === "session.deleted") {
            const item = sessions.get(id);
            const pinned = pallium.getPinnedContainer(id), actor = pallium.getPinnedActor(id);
            const known = item?.containerRef || pinned;
            const detaching = detach(id, item); // retire runs before this promise's first yield.
            const started = retirement;
            const current = () => !disposed && !sessions.has(id) && started === retirement &&
              pallium.getPinnedContainer(id) === pinned && pallium.getPinnedActor(id) === actor;
            await detaching;
            if (!current()) continue;
            const container = known || await pallium.deriveContainerRef(cwd, abort.signal);
            if (!current()) continue;
            await pallium.relayRequest("POST", "/relay/sessions/close", {
              runtime: "opencode", session_ref: id, container_ref: container,
            }, pallium.HTTP_TIMEOUT_MS, abort.signal);
            if (current()) pallium.removeSessionPin(id);
          } else if (event.type === "session.execution.succeeded" || event.type === "session.execution.failed" || event.type === "session.idle") {
            void ingestAssistant(id);
            // A refused successor retries when its chat goes idle: the old instance may have stopped and
            // the unsettled wake input drained. A still-live old lease gets one retry after it can lapse.
            // One retry in flight per chat across these events and the delayed retry; a
            // rejection defers only this chat.
            const item = sessions.get(id);
            if (item?.enrollRefused && !enrollmentInFlight(item)) {
              const current = enrollCurrent(id, item);
              void retryEnroll(id, item).then((ok) => {
                if (ok !== false || !current() || !item.enrollRefused || item.enrollRetry) return;
                const retry = item.enrollRetry = rest(16000)
                  .then(() => current() && item.enrollRefused && retryEnroll(id, item))
                  .finally(() => { if (item.enrollRetry === retry) item.enrollRetry = null; });
              });
            }
          } else if (event.type === "session.created") {
            void restore(id);
          }
        }
      } catch (error) { if (!disposed) log(`V2 event stream failed: ${String(error)}`); }
      finally {
        freshWitnessEnabled = false;
        for (const item of sessions.values()) item.witness = null;
      }
    })();
    let discovering = false;
    const rest = (ms) => new Promise((resolve) => { const t = setTimeout(resolve, ms); t.unref?.(); });
    const enrollmentGuard = (item, current, onLate) => {
      const signal = item.abort.signal;
      if (!backgroundLookups.has(signal)) backgroundLookups.set(signal, {});
      return ownershipGuard(signal, current, backgroundLookups.get(signal), onLate);
    };
    const enrollmentBatch = (items, visit) => {
      const next = items.values();
      return Promise.all(Array.from({ length: Math.min(MAX_ENROLLMENT_WORKERS, items.length) }, async () => {
        for (const item of next) {
          if (disposed) return;
          await visit(item);
        }
      }));
    };
    // During reconnect, keep each pending binding's cadence. An in-flight binding
    // with no queued repair can still need one if its current attempt fails.
    const enrollEach = (items) => enrollmentBatch(items, ([id, item]) => {
      if (!live(id, item) || item.custodyDeferred || enrollmentRepairs.get(item)?.current()) return;
      return enroll(id, item, null, { initial: true, nativeGuard: enrollmentGuard(item, enrollCurrent(id, item)) });
    });
    const discover = async () => {
      if (disposed || !discoveryNeeded || discovering) return;
      discovering = true;
      const started = retirement;
      try {
        const container = await pallium.deriveContainerRef(cwd, abort.signal);
        if (disposed || started !== retirement) return;
        const listed = await pallium.relayRequest("GET", "/relay/sessions", {
          runtime: "opencode", container_ref: container, include_inactive: false, native_location: cwd,
        }, pallium.HTTP_TIMEOUT_MS, abort.signal);
        if (disposed || started !== retirement || !Array.isArray(listed)) return;
        discoveryNeeded = listed.length === 0;
        const missed = [];
        await enrollmentBatch(listed, async (session) => {
          if (started !== retirement || !session?.session_ref) return;
          const item = state(session.session_ref);
          const signal = item.abort.signal;
          const bound = enrollCurrent(session.session_ref, item);
          const { enrollmentInvalidation, enrollSuccess } = item;
          const current = () => bound() && item.enrollmentInvalidation === enrollmentInvalidation &&
            item.enrollSuccess === enrollSuccess && started === retirement;
          const guard = enrollmentGuard(item, current, () => { discoveryNeeded = true; });
          const ownership = await owned(session.session_ref, item, signal, undefined, guard);
          if (!current()) return;
          const pinned = pallium.getPinnedContainer(session.session_ref);
          if (pinned && pinned !== container || item.containerRef && item.containerRef !== container) return;
          if (ownership === null && session.runtime === "opencode" && session.container_ref === container &&
               typeof session.endpoint_id === "string" && Number.isInteger(session.scope_generation)) {
            missed.push({ item, session, signal, current, guard });
          }
          if (!ownership) return;
          item.containerRef = container;
          if (remember(session.session_ref, item, session, true))
            await enroll(session.session_ref, item, null, {
              initial: true, nativeGuard: enrollmentGuard(item, enrollCurrent(session.session_ref, item)),
            });
        });
        if (started !== retirement) discoveryNeeded = true;
        await enrollmentBatch(missed, async ({ item, session, signal, current, guard }) => {
          if (!current() || backgroundLookups.get(signal)?.lookup) return;
          const id = session.session_ref;
          const exact = await pallium.relayRequest("GET", "/relay/sessions", {
            runtime: "opencode", session_ref: id, container_ref: container, include_inactive: false, native_location: cwd,
          }, pallium.HTTP_TIMEOUT_MS, signal);
          if (!current() || !Array.isArray(exact) || exact.length !== 1) return;
          const [fresh] = exact;
          if (fresh?.endpoint_id !== session.endpoint_id || fresh.scope_generation !== session.scope_generation) return;
          if (!await owned(id, item, signal, undefined, guard, true) || !current()) return;
          item.containerRef = container;
          if (remember(id, item, fresh, true)) await enroll(id, item, null, {
            exactNativeId: true, nativeGuard: enrollmentGuard(item, enrollCurrent(id, item)),
          });
        });
      } catch (error) { if (!disposed) log(`V2 discovery deferred: ${String(error)}`); }
      finally { discovering = false; }
    };
    void discover();
    // Only active recovery and one instance-level discovery use the maintenance tick.
    const timer = setInterval(() => {
      void discover();
      for (const binding of pendingReceipts) void maintainReceipts(binding);
      for (const binding of delayedPolls) {
        if (binding.retryAt > performance.now()) continue;
        delayedPolls.delete(binding);
        queuePoll(binding);
      }
      for (const binding of activeWakes) queuePoll(binding);
      drainPolls();
    }, POLL_MS);
    const waitForMail = async () => {
      let backoff = POLL_MS;
      let reenroll = false;
      let enrollmentPass = null;
      let tokenless = 30000;
      const requestEnrollmentPass = () => {
        reenroll = true;
        if (enrollmentPass) return;
        enrollmentPass = (async () => {
          while (reenroll && !disposed) {
            reenroll = false;
            try {
              await enrollEach([...sessions]);
            } catch (error) {
              if (!disposed) log(`V2 enrollment pass deferred: ${String(error)}`);
            }
          }
          enrollmentPass = null;
        })();
      };
      while (!disposed) {
        const token = waitToken;
        if (!token) {
          if (enrollmentPass) {
            // Another binding may still be recovering when the first token arrives.
            await Promise.race([enrollmentPass, new Promise((resolve) => { tokenArrived = resolve; })]);
            if (disposed || waitToken) continue;
          }
          if (!waitToken) {
            await Promise.race([new Promise((resolve) => { tokenArrived = resolve; }), rest(tokenless)]);
            // Still no token (Relay unreachable, or every enrollment refused): one instance-level
            // pass, backed off to 5 min. It stops once any chat enrolls; no per-chat queue.
            if (!waitToken && !disposed) {
              if (sessions.size > 0) requestEnrollmentPass();
              tokenless = Math.min(tokenless * 2, 300000);
            }
          }
          continue;
        }
        tokenless = 30000;
        let unauthorized = false;
        const result = await pallium.relayRequest("POST", "/relay/opencode/wake/wait",
          { owner_id: ownerId, wait_token: token, timeout_seconds: 25 }, 30000, abort.signal,
          (status) => { unauthorized = status === 401; });
        if (disposed) return;
        if (unauthorized) {
          if (waitToken === token) waitToken = null;
        } else if (!Array.isArray(result?.endpoint_ids)) {
          await rest(backoff);
          backoff = Math.min(backoff * 2, 30000);
        } else {
          backoff = POLL_MS;
          for (const endpointId of result.endpoint_ids) {
            const binding = wakeBindings.get(endpointId);
            if (!binding) continue;
            binding.hinted = true;
            queuePoll(binding);
          }
          drainPolls();
        }
        // A sibling can learn the new hub token while other bindings still need to rejoin.
        if (!disposed && (unauthorized || (waitToken && waitToken !== token))) requestEnrollmentPass();
      }
    };
    void waitForMail();
    timer.unref?.();
    return () => {
      if (cleanup) return cleanup;
      disposed = true;
      // Publish the cleanup promise before abort listeners can re-enter disposal.
      cleanup = Promise.resolve().then(async () => {
        clearInterval(timer);
        clearTimeout(enrollmentTimer);
        abort.abort();
        const pending = [...sessions].filter(([, item]) => item.endpointId && item.containerRef)
          .map(([id, item]) => ({ operation: "detach", ...base(id, item), container_ref: item.containerRef }));
        for (const [id, item] of sessions) retire(id, item);
        const retired = await Promise.allSettled(registrations.map(async (registration) => registration.dispose()));
        await events;
        const remote = new AbortController();
        const deadline = setTimeout(() => remote.abort(), 500);
        try {
          await Promise.all(Array.from({ length: Math.min(4, pending.length) }, async () => {
            while (pending.length && !remote.signal.aborted) {
              await pallium.relayRequest("POST", "/relay/opencode/wake", pending.shift(), 500, remote.signal);
            }
          }));
        } finally { clearTimeout(deadline); }
        const failures = retired.filter((result) => result.status === "rejected");
        if (failures.length) throw new AggregateError(failures.map((result) => result.reason), "Pallium hook disposal failed");
      });
      return cleanup;
    };
  },
};
