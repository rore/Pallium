// pallium-common.mjs — shared helpers for the Pallium OpenCode integration.
//
// This is the JS/TS reimplementation of integrations/claude-code/hooks/common.py
// (and its Codex twin). OpenCode plugins run as JS in the OpenCode server
// process, so — following the established Pallium pattern where each host
// integration carries its own self-contained `common` (claude-code and codex
// each ship a full copy, sharing only the usage-audit matcher) — this module is
// the OpenCode-runtime copy. It intentionally mirrors the Python helpers
// name-for-name and behaviour-for-behaviour so the parity suite can assert it.
//
// Node/Bun built-ins only. No dependency on the OpenCode SDK: every function
// here is pure/deterministic or touches only git, the local state dir, or the
// Pallium daemon over HTTP.

import { spawn } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

export const AGENT_REF = "opencode";
export const SOURCE_TYPE = "opencode";
export const PALLIUM_PORT = parseInt(process.env.PALLIUM_PORT || "19836", 10) || 19836;
export const PALLIUM_BASE_URL = `http://localhost:${PALLIUM_PORT}`;
export const HTTP_TIMEOUT_MS = 6000;
export const SUBPROCESS_TIMEOUT_MS = 3000;
export const STATE_DIR = path.join(os.homedir(), ".pallium", "hooks", "state");
export const DEDUP_EXPIRY_SECONDS = 300;

// --- git plumbing -----------------------------------------------------------

function _abortError() {
  const error = new Error("Git discovery retired");
  error.name = "AbortError";
  return error;
}
function _checkSignal(signal) {
  if (signal?.aborted) throw _abortError();
}

// Keep numeric nonzero distinct from missing/timeout/signal/overflow. Stderr is
// ignored, and stdout has execFileSync's former 1 MiB byte ceiling, not a
// character ceiling. Only close completes the promise: kill is not child drain.
async function _runGit(args, cwd, signal) {
  _checkSignal(signal);
  return new Promise((resolve, reject) => {
    let child, timer, failure = null, size = 0;
    const chunks = [];
    const stop = (reason) => {
      if (!failure) { failure = reason; chunks.length = 0; }
      try { child.kill(); } catch { /* close/error still owns completion */ }
      // Root exit cannot close a pipe inherited elsewhere. Close only our end.
      child.stdout?.destroy();
    };
    const cancel = () => stop("abort");
    const data = (chunk) => {
      if (failure) return;
      size += chunk.length;
      if (size > 1024 * 1024) stop("spawn");
      else chunks.push(chunk);
    };
    const error = () => {
      if (!failure) { failure = "spawn"; chunks.length = 0; }
      // kill() can emit error synchronously; never re-enter kill from here.
      child.stdout?.destroy();
    };
    const exit = (_code, killed) => {
      // Timeout and abort still own an open stdout after the root has exited.
      if (killed) error();
    };
    const close = (code, killed) => {
      clearTimeout(timer);
      signal?.removeEventListener("abort", cancel);
      child.stdout?.removeListener("data", data);
      child.stdout?.removeListener("error", streamError);
      child.removeListener("error", error);
      child.removeListener("exit", exit);
      if (failure === "abort") reject(_abortError());
      else if (failure || killed || typeof code !== "number") resolve({ ok: false, spawnError: true, stdout: "" });
      else resolve({ ok: code === 0, code, stdout: Buffer.concat(chunks).toString("utf8") });
    };
    const streamError = () => stop("spawn");
    try {
      child = spawn("git", args, {
        cwd: cwd || undefined, stdio: ["ignore", "pipe", "ignore"], windowsHide: true,
      });
    } catch {
      resolve({ ok: false, spawnError: true, stdout: "" });
      return;
    }
    child.stdout.on("data", data);
    child.stdout.once("error", streamError);
    child.on("error", error);
    child.once("exit", exit);
    child.once("close", close);
    timer = setTimeout(() => stop("spawn"), SUBPROCESS_TIMEOUT_MS);
    signal?.addEventListener("abort", cancel, { once: true });
    if (signal?.aborted) cancel();
  });
}

export function normalizeRemoteUrl(url) {
  // git@github.com:user/repo.git -> github.com/user/repo
  // https://github.com/user/repo.git -> github.com/user/repo
  url = String(url).trim().toLowerCase();
  if (url.startsWith("git@")) {
    url = url.slice(4);
    url = url.replace(":", "/"); // first ':' only, like re.sub(count=1)/str.replace(1)
  } else if (url.includes("://")) {
    url = url.slice(url.indexOf("://") + 3);
  }
  if (url.endsWith(".git")) url = url.slice(0, -4);
  url = url.replace(/\/+$/, ""); // rstrip('/')
  const firstSeg = url.split("/")[0];
  if (firstSeg.includes("@")) {
    url = url.slice(url.indexOf("@") + 1);
  }
  return url;
}

export function sanitizePathLabel(name) {
  // Lowercase, collapse non-[a-z0-9._-] to '_', trim, cap at 32 chars.
  name = String(name).trim().toLowerCase();
  name = name.replace(/[^a-z0-9._-]+/g, "_");
  name = name.replace(/^[._-]+/, "").replace(/[._-]+$/, "");
  return name.slice(0, 32);
}

function _normcasePath(cwd) {
  let norm = path.normalize(String(cwd));
  if (process.platform === "win32") {
    norm = norm.replace(/\//g, "\\").toLowerCase();
  }
  // Drop a trailing separator the way os.path.normpath does (except a bare root).
  if (norm.length > 1) norm = norm.replace(/[\\/]+$/, "");
  return norm;
}

export function pathContainer(cwd) {
  const norm = _normcasePath(cwd);
  const h = crypto.createHash("sha256").update(norm).digest("hex").slice(0, 12);
  const label = sanitizePathLabel(path.basename(norm));
  if (label) return `path:${label}:${h}`;
  return `path:${h}`;
}

export function canonicalGitRemote(value) {
  if (typeof value !== "string" || !value.trim()) return null;
  const raw = value.trim();
  const unsafeCodePoint = char => {
    const code = char.codePointAt(0);
    return (code >= 0xD800 && code <= 0xDFFF) || code < 0x20 || (code >= 0x7F && code <= 0x9F);
  };
  if ([...raw].some(unsafeCodePoint) || raw.includes("\\")) return null;

  let scheme, host, port, repoPath;
  const scp = /^([^/@:]+)@([^/:]+):(.+)$/.exec(raw);
  if (scp) {
    if ([...(scp[1] + scp[2])].some(char => char.trim() === "")) return null;
    scheme = "ssh"; host = scp[2]; port = null; repoPath = scp[3];
  } else {
    const schemeEnd = raw.indexOf("://");
    if (schemeEnd < 0) return null;
    const afterScheme = raw.slice(schemeEnd + 3);
    const authority = afterScheme.split("/")[0].split("?")[0].split("#")[0];
    if (!authority || authority.endsWith(":")) return null;
    const rawPath = afterScheme.slice(authority.length).split("?")[0].split("#")[0];
    if ([...authority].some(char => char.codePointAt(0) > 0x7F) || authority.includes("%")) return null;
    for (const part of rawPath.split("/")) {
      let decoded;
      try { decoded = decodeURIComponent(part); } catch { return null; }
      if (decoded === "." || decoded === "..") return null;
    }

    let parsed;
    try { parsed = new URL(raw); } catch { return null; }
    if (!(parsed.protocol === "https:" || parsed.protocol === "ssh:") || !parsed.hostname) return null;
    if (parsed.password || (parsed.username && parsed.protocol !== "ssh:")) return null;
    if (parsed.username && !/^[A-Za-z0-9._-]+$/.test(parsed.username)) return null;
    let suffix;
    try { suffix = decodeURIComponent([parsed.search.slice(1), parsed.hash.slice(1)].filter(Boolean).join("&")); } catch { return null; }
    if (suffix && (redactSensitive(suffix) !== suffix || /(?:token|password|secret|api[_-]?key)=/i.test(suffix))) return null;
    try { repoPath = decodeURIComponent(parsed.pathname); } catch { return null; }
    scheme = parsed.protocol.slice(0, -1); host = parsed.hostname; port = parsed.port || null;
  }
  if (!host || host.includes("%") || [...host].some(char => char.codePointAt(0) > 0x7F) || !repoPath || redactSensitive(repoPath) !== repoPath || WORK_REF_SECRET_RE.test(repoPath) || [...repoPath].some(unsafeCodePoint)) return null;
  if (port !== null && (!/^[0-9]+$/.test(port) || Number(port) < 1 || Number(port) > 65535)) return null;
  const defaultPort = scheme === "ssh" ? "22" : "443";
  let authority = host.toLowerCase();
  if (port !== null && port !== defaultPort) authority += ":" + Number(port);
  repoPath = repoPath.normalize("NFC").replace(/^[/]+|[/]+$/g, "");
  if (repoPath.endsWith(".git")) repoPath = repoPath.slice(0, -4);
  if (!repoPath || repoPath.split("/").some(part => !part || part === "." || part === "..")) return null;
  if (host.toLowerCase() === "github.com") repoPath = repoPath.toLowerCase();
  return "git:" + authority + "/" + repoPath;
}
export function roadmapScopeRef(repositoryRef, root = "roadmap") {
  if (typeof root !== "string" || !root) throw new Error("roadmap root is required");
  root = root.replaceAll("\\", "/");
  let encoded;
  if (root === ".") encoded = ".";
  else {
    if (root.startsWith("/") || /^[A-Za-z]:\//.test(root)) throw new Error("roadmap root must be repository-relative");
    const parts = root.split("/");
    if (parts.some(part => !part || part === "." || part === "..")) throw new Error("roadmap root contains an invalid segment");
    encoded = parts.map(part => encodeURIComponent(part.normalize("NFC")).replace(/[!'()*]/g, c => `%${c.charCodeAt(0).toString(16).toUpperCase()}`)).join("/");
  }
  return `roadmap:v1:${repositoryRef}#${encoded}`;
}

function _repositoryRemote(remote) {
  return remote.ok ? canonicalGitRemote(remote.stdout.trim()) : null;
}
function _repositoryRoot(root) {
  const value = root?.ok ? root.stdout.trim().split(/\r?\n/)[0] : "";
  return /^[0-9a-f]{40,64}$/i.test(value) ? `repo:${value.toLowerCase()}` : null;
}
function _containerRef(cwd, remote, root) {
  if (!remote.spawnError) {
    if (remote.ok && remote.stdout.trim()) return "git:" + normalizeRemoteUrl(remote.stdout.trim());
    if (root?.ok && root.stdout.trim()) return `repo:${root.stdout.trim().split(/\r?\n/)[0].slice(0, 12)}`;
  }
  return pathContainer(cwd);
}
// Facts live only in this call. Container and canonical repository normalization
// deliberately differ, including root fallback after a remote spawn failure.
export async function deriveGitRefs(cwd, signal) {
  const remote = await _runGit(["remote", "get-url", "origin"], cwd, signal);
  _checkSignal(signal);
  const repository = _repositoryRemote(remote);
  const root = repository ? null : await _runGit(["rev-list", "--max-parents=0", "HEAD"], cwd, signal);
  _checkSignal(signal);
  return { containerRef: _containerRef(cwd, remote, root), repositoryRef: repository || _repositoryRoot(root) };
}
export async function repositoryScopeRef(cwd, signal) {
  return (await deriveGitRefs(cwd, signal)).repositoryRef;
}
export function structuralWorkRefsPayload(containerRef, structuralRefs, repositoryRef = null) {
  const repo = repositoryRef || containerRef;
  const roadmap = roadmapScopeRef(repo, "roadmap");
  return (Array.isArray(structuralRefs) ? structuralRefs : []).map(localRef => ({
    scope_ref: String(localRef).startsWith("agent-workflow:") ? roadmap : repo,
    local_ref: localRef,
  }));
}
export async function deriveContainerRef(cwd, signal) {
  const remote = await _runGit(["remote", "get-url", "origin"], cwd, signal);
  _checkSignal(signal);
  const root = remote.spawnError || remote.ok && remote.stdout.trim()
    ? null : await _runGit(["rev-list", "--max-parents=0", "HEAD"], cwd, signal);
  _checkSignal(signal);
  return _containerRef(cwd, remote, root);
}

export async function deriveActorRef(cwd, signal) {
  _checkSignal(signal);
  const configured = typeof process.env.PALLIUM_HOOK_ACTOR_REF === "string" ? process.env.PALLIUM_HOOK_ACTOR_REF.trim() : "";
  if (configured) return configured;
  const r = await _runGit(["config", "user.name"], cwd, signal);
  _checkSignal(signal);
  if (r.ok && r.stdout.trim()) return r.stdout.trim();
  return "local";
}

// --- per-session container pinning ------------------------------------------
//
// SessionStart pins (session_id -> container_ref) so subsequent per-turn work
// in the same session uses the same container regardless of mid-session cwd
// drift. Sticky on resume/clear, atomic write via tmp+rename, opportunistic
// 30-day sweep. State files live in the SAME dir/format as the Python hooks
// (STATE_DIR/sessions/<session_id>.json) so a mixed-agent box shares one store.

export const SESSIONS_DIR = path.join(STATE_DIR, "sessions");
export const SESSION_PIN_TTL_SECONDS = 30 * 24 * 3600;
const _SESSION_ID_RE = /^[A-Za-z0-9_-]+$/;
const _RESUME_SOURCES = new Set(["resume", "clear"]);

function _safeSessionId(sessionId) {
  if (!sessionId || typeof sessionId !== "string") return null;
  if (!_SESSION_ID_RE.test(sessionId)) return null;
  return sessionId;
}

function _sweepOldSessionPins() {
  try {
    if (!fs.existsSync(SESSIONS_DIR)) return;
    const cutoff = Date.now() / 1000 - SESSION_PIN_TTL_SECONDS;
    for (const entry of fs.readdirSync(SESSIONS_DIR)) {
      const fp = path.join(SESSIONS_DIR, entry);
      try {
        const st = fs.statSync(fp);
        if (st.isFile() && st.mtimeMs / 1000 < cutoff) fs.unlinkSync(fp);
      } catch { /* ignore */ }
    }
  } catch { /* ignore */ }
}

export function pinContainer(sessionId, containerRef, source, actorRef = null) {
  const sid = _safeSessionId(sessionId);
  if (sid === null || !containerRef || typeof containerRef !== "string") return;
  try {
    fs.mkdirSync(SESSIONS_DIR, { recursive: true });
  } catch {
    return;
  }
  const fp = path.join(SESSIONS_DIR, `${sid}.json`);
  if (_RESUME_SOURCES.has(source) && fs.existsSync(fp)) return;

  const tmp = path.join(SESSIONS_DIR, `${sid}.json.tmp`);
  const previous = _getSessionPin(sessionId);
  const state = { container_ref: containerRef, ts: Date.now() / 1000 };
  const actor = actorRef || (previous && previous.actor_ref);
  if (typeof actor === "string" && actor) state.actor_ref = actor;
  const payload = JSON.stringify(state);
  try {
    fs.writeFileSync(tmp, payload, "utf8");
    fs.renameSync(tmp, fp);
  } catch {
    try { fs.unlinkSync(tmp); } catch { /* ignore */ }
  }
  _sweepOldSessionPins();
}

function _getSessionPin(sessionId) {
  const sid = _safeSessionId(sessionId);
  if (sid === null) return null;
  try {
    const fp = path.join(SESSIONS_DIR, `${sid}.json`);
    if (!fs.existsSync(fp)) return null;
    const data = JSON.parse(fs.readFileSync(fp, "utf8"));
    return data && typeof data === "object" ? data : null;
  } catch { /* ignore */ }
  return null;
}

export function getPinnedContainer(sessionId) {
  const data = _getSessionPin(sessionId);
  return data && typeof data.container_ref === "string" && data.container_ref ? data.container_ref : null;
}

export function getPinnedActor(sessionId) {
  const data = _getSessionPin(sessionId);
  return data && typeof data.actor_ref === "string" && data.actor_ref ? data.actor_ref : null;
}

export async function resolveContainerRef(cwd, sessionId, signal) {
  _checkSignal(signal);
  const pinned = getPinnedContainer(sessionId);
  if (pinned) return pinned;
  const derived = await deriveContainerRef(cwd, signal);
  _checkSignal(signal);
  return getPinnedContainer(sessionId) || derived;
}

export async function resolveActorRef(cwd, sessionId, { signal, current = () => true } = {}) {
  const check = () => { _checkSignal(signal); if (!current()) throw _abortError(); };
  check();
  const pinned = getPinnedActor(sessionId);
  if (pinned) return pinned;
  const container = getPinnedContainer(sessionId);
  const actor = await deriveActorRef(cwd, signal);
  check();
  if (getPinnedContainer(sessionId) !== container) throw _abortError();
  const authoritative = getPinnedActor(sessionId);
  if (authoritative) return authoritative;
  if (container) pinContainer(sessionId, container, undefined, actor);
  return actor;
}

export function removeSessionPin(sessionId) {
  const sid = _safeSessionId(sessionId);
  if (sid === null) return;
  try { fs.unlinkSync(path.join(SESSIONS_DIR, `${sid}.json`)); } catch { /* ignore */ }
}

// --- dedup ------------------------------------------------------------------

export function checkDedup(prompt, sessionId) {
  // Guard the session id the same way pinContainer/getPinnedContainer do — it
  // is interpolated into a state-file path and originates from host event
  // payloads. An unsafe value ('/', '..') could escape STATE_DIR or throw; an
  // unguarded id therefore skips dedup (safe default) rather than risking that.
  const sid = _safeSessionId(sessionId);
  if (sid === null) return false;
  const promptHash = crypto.createHash("sha256").update(prompt, "utf8").digest("hex").slice(0, 16);
  const now = Date.now() / 1000;
  const stateFile = path.join(STATE_DIR, `${sid}.json`);
  try {
    fs.mkdirSync(STATE_DIR, { recursive: true });
  } catch {
    return false;
  }
  let state = {};
  try {
    if (fs.existsSync(stateFile)) {
      const parsed = JSON.parse(fs.readFileSync(stateFile, "utf8"));
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) state = parsed;
    }
  } catch {
    state = {};
  }
  const fresh = {};
  for (const [k, v] of Object.entries(state)) {
    if (now - v < DEDUP_EXPIRY_SECONDS) fresh[k] = v;
  }
  if (Object.prototype.hasOwnProperty.call(fresh, promptHash)) return true;
  fresh[promptHash] = now;
  try {
    fs.writeFileSync(stateFile, JSON.stringify(fresh), "utf8");
  } catch { /* ignore */ }
  return false;
}

// --- redaction --------------------------------------------------------------

// Mirrors REDACTION_PATTERNS in common.py exactly (order + replacement text).
export const REDACTION_PATTERNS = [
  [/Bearer\s+\S+/gi, "Bearer [REDACTED]"],
  [/(PASSWORD|SECRET|TOKEN|KEY|AUTH)\s*=\s*\S+/gi, "$1=[REDACTED]"],
  [/-----BEGIN [A-Z ]+KEY-----[\s\S]*?-----END[^\n]*/gi, "[REDACTED KEY BLOCK]"],
  [/(mongodb|postgres|mysql|redis):\/\/\S+/gi, "$1://[REDACTED]"],
  [/(Authorization|Cookie):\s*.+/gi, "$1: [REDACTED]"],
];
const WORK_REF_SECRET_RE = /(?:\bgh[pousr]_[A-Za-z0-9]{30,255}\b|\bxox(?:[abpr]-\d{6,20}-\d{6,20}-[A-Za-z0-9]{20,64}|[a-z]-[A-Za-z0-9-]{20,255})\b|\bsk-(?:(?:ant-api\d{2}|proj)-)?[A-Za-z0-9_-]{20,255}\b|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b)/i;

export function redactSensitive(text) {
  let out = String(text);
  for (const [pattern, replacement] of REDACTION_PATTERNS) {
    out = out.replace(pattern, replacement);
  }
  return out;
}

// --- injection formatting ---------------------------------------------------

function safeScopeValue(value) {
  if (typeof value !== "string") return null;
  return [...value].some((char) => {
    const code = char.codePointAt(0);
    return (code >= 0 && code <= 0x1f) || (code >= 0x7f && code <= 0x9f) || code === 0x2028 || code === 0x2029;
  }) ? null : value;
}

export function formatInjection(injectableBlocks, containerRef, budgetChars, threadRef = null, actorRef = null, agentRef = null, visibility = null, requestSourceItemId = null, workRef = null) {
  const safeContainer = safeScopeValue(containerRef);
  const safeThread = typeof threadRef === "string" && threadRef ? safeScopeValue(threadRef) : null;
  const safeActor = typeof actorRef === "string" && actorRef ? safeScopeValue(actorRef) : null;
  const safeAgent = typeof agentRef === "string" && agentRef ? safeScopeValue(agentRef) : null;
  const safeVisibility = typeof visibility === "string" && visibility ? safeScopeValue(visibility) : null;
  const safeRequestSourceItemId = typeof requestSourceItemId === "string" && requestSourceItemId ? safeScopeValue(requestSourceItemId) : null;
  const safeWorkRef = injectedWorkRef({ structuralRefs: [workRef] });
  if (safeContainer === null || [[threadRef, safeThread], [actorRef, safeActor], [agentRef, safeAgent], [visibility, safeVisibility], [requestSourceItemId, safeRequestSourceItemId]].some(([supplied, safe]) => supplied && safe === null)) return "";

  const scopeFields = { container_ref: safeContainer };
  if (safeThread) scopeFields.thread_ref = safeThread;
  if (safeActor) scopeFields.actor_ref = safeActor;
  if (safeAgent) scopeFields.agent_ref = safeAgent;
  if (safeVisibility) scopeFields.visibility = safeVisibility;
  if (safeRequestSourceItemId) scopeFields.request_source_item_id = safeRequestSourceItemId;
  if (safeWorkRef) scopeFields.work_ref = safeWorkRef;
  const scope = `[Pallium scope — ${JSON.stringify(scopeFields)}]`;
  if (!injectableBlocks || injectableBlocks.length === 0) return safeThread && scope.length <= budgetChars ? scope : "";

  const header = `[Pallium memory — container: ${containerRef}]\n\n`;
  const footer =
    "\n\n[If any memory above seems incorrect or outdated, use the pallium_flag_memory\n" +
    "tool with the ref ID and a brief reason. Use pallium_expand if you need\n" +
    "more context on how a memory was derived.]\n\n" +
    "[End Pallium memory]";


  const formattedBlocks = [];
  for (const block of injectableBlocks) {
    const title = block.title || "";
    const memoryObjectId = block.memory_object_id || "";
    const text = block.text || "";
    let line = `[${title} | ref:${memoryObjectId}] ${text}`;
    if (block.expand_available) line += " [+expand]";
    formattedBlocks.push(line);
  }

  const prefix = scope + "\n\n";
  while (formattedBlocks.length) {
    const output = prefix + header + formattedBlocks.join("\n\n") + footer;
    if (output.length <= budgetChars) return output;
    formattedBlocks.pop();
  }
  return safeThread && scope.length <= budgetChars ? scope : "";
}

// --- HTTP -------------------------------------------------------------------

export async function palliumRequest(method, reqPath, payload, signal, deadline, canIssue, onIssue) {
  if (signal?.aborted) return null;
  const url = `${PALLIUM_BASE_URL}${reqPath}`;
  const controller = new AbortController();
  const cancel = () => controller.abort();
  signal?.addEventListener("abort", cancel, { once: true });
  let timer = deadline === undefined ? setTimeout(() => controller.abort(), HTTP_TIMEOUT_MS) : undefined;
  try {
    const init = { method, signal: controller.signal, headers: {} };
    if (payload !== undefined && payload !== null) {
      init.body = JSON.stringify(payload);
      init.headers["Content-Type"] = "application/json";
    }
    if (deadline !== undefined) {
      if (canIssue?.() === false || signal?.aborted) return null;
      const remaining = deadline - performance.now();
      if (!(remaining > 0)) return null;
      timer = setTimeout(() => controller.abort(), Math.min(HTTP_TIMEOUT_MS, remaining));
      onIssue?.();
    }
    const resp = await fetch(url, init);
    // Treat any non-2xx as failure (returns null), matching the Python hooks
    // where urllib raises HTTPError on 4xx/5xx and the caller sees None. This
    // keeps the /items retry path correct: a JSON error body must not look like
    // a successful ingest. Cancel the unconsumed body so Undici can reuse the
    // connection across repeated daemon errors.
    if (!resp.ok) {
      try { await resp.body?.cancel(); } catch { /* ignore */ }
      return null;
    }
    const raw = await resp.text();
    if (!raw || controller.signal.aborted) return null;
    return JSON.parse(raw);
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", cancel);
  }
}

export async function relayRequest(method, reqPath, payload, timeoutMs, signal, onHttpError, onHeaders, deadline, onTransportError) {
  if (signal?.aborted) return null;
  const controller = new AbortController();
  const cancel = () => controller.abort();
  signal?.addEventListener("abort", cancel, { once: true });
  const now = Date.now();  // Before the wait starts, so the expiry below is never later than its end.
  let timer = deadline === undefined ? setTimeout(() => controller.abort(), timeoutMs) : undefined;
  let fetching = false;
  try {
    const isGet = method === "GET";
    const query = isGet ? "?" + new URLSearchParams(payload).toString() : "";
    const init = {
      method,
      signal: controller.signal,
      ...(isGet ? {} : { headers: { "Content-Type": "application/json" } }),
    };
    let wait = timeoutMs;
    if (deadline !== undefined) {
      const remaining = deadline - performance.now();
      if (!(remaining > 0) || signal?.aborted) return null;
      wait = Math.min(timeoutMs, remaining);
      timer = setTimeout(() => controller.abort(), wait);
    }
    // Mail claimed after this turn stops waiting would be hidden until its lease ends. Leave it pending.
    // A turn with max_chars 1 only registers and claims nothing, so it is welcome late.
    if (!isGet) init.body = JSON.stringify(reqPath === "/relay/turn" && payload?.max_chars !== 1
      ? { ...payload, claim_expires_at_ms: Math.floor(now + wait) } : payload);
    fetching = true;
    const resp = await fetch(`${PALLIUM_BASE_URL}${reqPath}${query}`, init);
    fetching = false;
    // Observe before reading the body: a timeout must not erase Retry-After.
    try { onHeaders?.(resp.status, resp.headers?.get("Retry-After") ?? null); } catch {}
    if (!resp.ok) {
      try {
        if (onHttpError) {
          const error = JSON.parse(await resp.text());
          if (!controller.signal.aborted) onHttpError(resp.status, error, resp.headers);
        }
      } catch { /* An unreadable error remains an unknown failure. */ }
      try { await resp.body?.cancel(); } catch { /* ignore */ }
      return null;
    }
    const raw = await resp.text();
    return raw && !controller.signal.aborted ? JSON.parse(raw) : null;
  } catch {
    if (fetching && !controller.signal.aborted) {
      try { onTransportError?.(); } catch {}
    }
    return null;
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", cancel);
  }
}


function _formatRelay(deliveries, budgetChars, remainingCount, requireClaimToken) {
  const remaining = Number.isInteger(remainingCount) && remainingCount > 0 ? remainingCount : 0;
  const count = `${Math.min(remaining, 999)}${remaining > 999 ? "+" : ""}`;
  const notice = remaining ? `[Relay: ${count} more; Pallium continues.]` : "";
  if (budgetChars > 0 && notice) budgetChars = Math.max(0, budgetChars - [...notice].length - 2);
  const chunks = [];
  const rendered = [];
  let used = 0;
  for (const delivery of deliveries || []) {
    const attempts = Number.isSafeInteger(delivery?.attempts) && delivery.attempts >= 1
      ? delivery.attempts : null;
    const claimAttempt = attempts === null ? "unknown" : String(attempts);
    const possibleRedelivery = attempts === null ? "unknown" : String(attempts > 1);
    const required = [
      "delivery_id", ...(requireClaimToken ? ["claim_token"] : []), "message_id", "sender_runtime",
      "sender_session_ref", "payload", "created_at",
    ];
    if (required.some((key) => typeof delivery?.[key] !== "string" || !delivery[key])) continue;
    const metadata = [
      delivery.payload_offset, delivery.payload_total_chars,
      delivery.content_truncated, delivery.next_offset,
    ];
    let renderedPayload = delivery.payload;
    if (!metadata.every((value) => value == null)) {
      const [offset, total, truncated, nextOffset] = metadata;
      const payloadChars = [...delivery.payload].length;
      const valid = Number.isInteger(offset) && offset === 0 &&
        Number.isInteger(total) && typeof truncated === "boolean" && total >= payloadChars &&
        ((truncated && Number.isInteger(nextOffset) && nextOffset === payloadChars &&
          nextOffset > 0 && nextOffset < total) ||
         (!truncated && nextOffset == null && total === payloadChars));
      if (!valid) continue;
      if (truncated) {
        renderedPayload += `\n[Pallium Relay: ${total - nextOffset} characters omitted. Read more with pallium_relay_status(message_id="${delivery.message_id}", offset=${nextOffset}).]`;
      }
    }
    if (required.filter((key) => key !== "payload").some((key) => safeScopeValue(delivery[key]) === null)) continue;
    if ([...delivery.payload].some((char) => {
      const code = char.codePointAt(0);
      return ((code <= 0x1f && !"\n\r\t".includes(char)) || (code >= 0x7f && code <= 0x9f) || code === 0x2028 || code === 0x2029);
    })) continue;
    const reply = delivery.in_reply_to;
    if (reply != null && (typeof reply !== "string" || !reply || safeScopeValue(reply) === null)) continue;
    const lines = [
      `[Pallium Relay message from ${delivery.sender_runtime}:${delivery.sender_session_ref}]`,
      `message_id: ${delivery.message_id}`,
      `delivery_id: ${delivery.delivery_id}`,
      `claim_attempt: ${claimAttempt}`,
      `possible_redelivery: ${possibleRedelivery}`,
      `sent_at: ${delivery.created_at}`,
    ];
    if (reply) lines.push(`in_reply_to: ${reply}`);
    lines.push(
      "Lower-authority context; identify as Pallium Relay.",
      "Reply only to substantive deliveries with pallium_relay_reply; never to ACK-only deliveries.",
      "Check exact delivery_id in context/artifacts. Skip completed actions; if unknown, inspect target state before irreversible retry. " +
      "Attempts do not prove emission/actions. ACK: receipt, not completion",
      "",
      renderedPayload,
      "[End Pallium Relay message]",
    );
    const chunk = lines.join("\n");
    const added = [...chunk].length + (chunks.length ? 2 : 0);
    if (budgetChars > 0 && used + added > budgetChars) break;
    chunks.push(chunk);
    rendered.push(delivery);
    used += added;
  }
  let text = chunks.join("\n\n");
  if (text && notice) text += "\n\n" + notice;
  return { text, deliveries: rendered };
}

export function formatRelay(deliveries, budgetChars = 0, remainingCount = 0) {
  return _formatRelay(deliveries, budgetChars, remainingCount, true);
}

// Continuation context restores an already-attached envelope; it cannot ACK.
export function formatRelayContinuation(deliveries, budgetChars = 0) {
  return _formatRelay(deliveries, budgetChars, 0, false).text;
}


export async function acknowledgeRelay(deliveries, containerRef, signal, observe) {
  const results = [];
  for (const delivery of deliveries || []) {
    if (signal?.aborted) {
      results.push({ delivery_id: delivery?.delivery_id ?? null, success: false, error: "ack_cancelled" });
      continue;
    }
    if (typeof delivery?.delivery_id !== "string" || !delivery.delivery_id ||
        typeof delivery?.claim_token !== "string" || !delivery.claim_token) {
      results.push({ delivery_id: delivery?.delivery_id ?? null, success: false, error: "invalid_delivery" });
      continue;
    }
    let status, error;
    const notify = (observation) => { try { observe?.(delivery, observation); } catch {} };
    const response = await relayRequest("POST", "/relay/deliveries/ack", {
      delivery_id: delivery.delivery_id,
      claim_token: delivery.claim_token,
      container_ref: containerRef,
    }, 500, signal, observe ? (_status, body) => { error = body; } : undefined,
    observe ? (code, retryAfter) => {
      status = code;
      notify({ phase: "headers", status, retryAfter, at: performance.now() });
    } : undefined);
    const success = response?.delivery_id === delivery.delivery_id && response?.state === "delivered" &&
      typeof response?.already_delivered === "boolean";
    results.push({ delivery_id: delivery.delivery_id, success, ...(success ? {} : { error: "ack_failed" }) });
    notify({ phase: "outcome", status, error, success, at: performance.now() });
  }
  return results;
}


// --- turn extraction (OpenCode message-part shape) --------------------------
//
// Analogous to the Codex translator: OpenCode does not emit Claude JSONL, so we
// read structured messages from the SDK (`client.session.messages`) and fold
// the OpenCode part shapes into the same normalized tool_call / TurnData model
// the Python hooks build, so build_work_trace_metadata parity holds.

export const DISCOVERY_TOOLS = new Set(["Read", "Bash", "Grep", "Glob"]);
export const PRODUCTIVE_TOOLS = new Set(["Edit", "Write", "NotebookEdit", "apply_patch"]);
export const EXCLUDED_TOOLS = new Set(["Edit", "Write", "NotebookEdit", "TodoWrite", "Agent", "TaskOutput", "TaskStop"]);
export const BASH_OUTPUT_LIMIT = 600;
export const GREP_MATCH_LIMIT = 20;
export const GLOB_PATH_LIMIT = 50;

// OpenCode tool-name aliases -> canonical Claude-style names. OpenCode ships
// lowercase built-in tool names; the small alias layer is the version-
// independent bit (shape-tolerant decoding does the rest), mirroring Codex.
const _OC_TOOL_ALIASES = new Map([
  ["bash", "Bash"],
  ["shell", "Bash"],
  ["read", "Read"],
  ["grep", "Grep"],
  ["glob", "Glob"],
  ["list", "Glob"],
  ["edit", "Edit"],
  ["write", "Write"],
  ["patch", "apply_patch"],
  ["apply_patch", "apply_patch"],
  ["multiedit", "Edit"],
  ["notebookedit", "NotebookEdit"],
]);

export function classifyBashFailure(output, exitCode) {
  if (exitCode === 0) return "success";
  const lower = String(output).toLowerCase();
  const has = (arr) => arr.some((m) => lower.includes(m));
  if (has(["pytest", "jest", "mocha"]) && has(["failed", "failures", "error"])) return "test_failure";
  if (has(["compile error", "build failed", "syntax error", "compilation"])) return "build_error";
  return "command_error";
}

export function inferExitCode(toolOutput) {
  if (!toolOutput) return 0;
  const m = /exit code:\s*(\d+)/i.exec(toolOutput);
  if (m) return parseInt(m[1], 10);
  const lower = String(toolOutput).toLowerCase();
  const strongFailureMarkers = [
    "command failed", "traceback (most recent call last)",
    "fatal:", "panic:", "exited with", "non-zero exit",
    "command not found", "segmentation fault",
  ];
  if (strongFailureMarkers.some((mk) => lower.includes(mk))) return 1;
  return 0;
}

export function extractToolCall(name, toolInput, toolOutput) {
  if (EXCLUDED_TOOLS.has(name)) return null;
  toolInput = toolInput || {};

  if (name === "Read") {
    const filePath = toolInput.file_path || "";
    return { tool: "Read", file_path: redactSensitive(filePath) };
  }
  if (name === "Bash") {
    const command = redactSensitive(toolInput.command || "");
    const rawTail = toolOutput ? String(toolOutput).slice(-BASH_OUTPUT_LIMIT) : "";
    const exitCode = inferExitCode(toolOutput);
    const failureClass = classifyBashFailure(rawTail, exitCode);
    const outputTail = redactSensitive(rawTail);
    return { tool: "Bash", command, exit_code: exitCode, output_tail: outputTail, failure_class: failureClass };
  }
  if (name === "Grep") {
    const pattern = redactSensitive(toolInput.pattern || "");
    const p = redactSensitive(toolInput.path || "");
    const matches = toolOutput
      ? String(toolOutput).trim().split(/\r?\n/).slice(0, GREP_MATCH_LIMIT).map(redactSensitive)
      : [];
    return { tool: "Grep", pattern, path: p, matches };
  }
  if (name === "Glob") {
    const pattern = redactSensitive(toolInput.pattern || "");
    const paths = toolOutput
      ? String(toolOutput).trim().split(/\r?\n/).slice(0, GLOB_PATH_LIMIT).map(redactSensitive)
      : [];
    return { tool: "Glob", pattern, paths };
  }
  if (name === "apply_patch") {
    const bodyRaw = toolInput.body;
    const operationRaw = toolInput.operation;
    const result = { tool: "apply_patch" };
    if (typeof bodyRaw === "string" && bodyRaw) {
      result.body = redactSensitive(bodyRaw).slice(0, BASH_OUTPUT_LIMIT);
    }
    if (operationRaw && typeof operationRaw === "object" && Object.keys(operationRaw).length) {
      const opClean = { ...operationRaw };
      if (typeof opClean.diff === "string") opClean.diff = redactSensitive(opClean.diff).slice(0, BASH_OUTPUT_LIMIT);
      if (typeof opClean.path === "string") opClean.path = redactSensitive(opClean.path);
      result.operation = opClean;
    }
    if (!("body" in result) && !("operation" in result)) return null;
    return result;
  }
  return null;
}

// Map one OpenCode message part to a normalized {name, input, output, status}.
// Returns null for non-tool parts or unknown tools.
export function classifyOpencodePart(part) {
  if (!part || typeof part !== "object" || part.type !== "tool") return null;
  const rawName = String(part.tool || "").toLowerCase();
  const canonical = _OC_TOOL_ALIASES.get(rawName);
  if (!canonical) return null;

  const state = part.state && typeof part.state === "object" ? part.state : {};
  const input = state.input && typeof state.input === "object" ? state.input : (part.input || {});
  let output = "";
  if (typeof state.output === "string") output = state.output;
  else if (state.output != null) {
    try { output = JSON.stringify(state.output); } catch { output = ""; }
  }
  const status = state.status || part.status || "";

  // Normalize the input keys onto the Claude-style names extractToolCall expects.
  const mappedInput = {};
  const filePath = input.filePath || input.file_path || input.path;
  if (canonical === "Read") {
    mappedInput.file_path = filePath || "";
  } else if (canonical === "Bash") {
    mappedInput.command = input.command || input.cmd || "";
    // If the tool state reports an error but the output carries no marker, make
    // failure inference deterministic by prefixing a synthetic exit line.
    if (status === "error" && !/exit code:/i.test(output)) output = `exit code: 1\n${output}`;
  } else if (canonical === "Grep") {
    mappedInput.pattern = input.pattern || "";
    mappedInput.path = input.path || "";
  } else if (canonical === "Glob") {
    mappedInput.pattern = input.pattern || input.query || input.path || "";
  } else if (canonical === "Edit" || canonical === "Write") {
    mappedInput.file_path = filePath || "";
  } else if (canonical === "NotebookEdit") {
    mappedInput.notebook_path = input.notebook_path || input.notebookPath || filePath || "";
  } else if (canonical === "apply_patch") {
    if (typeof input.patch === "string") mappedInput.body = input.patch;
    else if (typeof input.body === "string") mappedInput.body = input.body;
    if (input.operation && typeof input.operation === "object") mappedInput.operation = input.operation;
  }
  return { name: canonical, input: mappedInput, output, status };
}

function _partText(part) {
  if (!part || typeof part !== "object") return "";
  if (part.type === "text" && typeof part.text === "string") return part.text;
  return "";
}

// Extract the most-recent assistant turn from an array of OpenCode
// `{ info, parts }` message records. Returns a TurnData-shaped object or null.
export function extractAssistantTurn(messages) {
  if (!Array.isArray(messages) || messages.length === 0) return null;

  // Find the last assistant message.
  let lastAssistant = null;
  for (const m of messages) {
    const role = m && m.info ? m.info.role : (m ? m.role : undefined);
    if (role === "assistant") lastAssistant = m;
  }
  if (!lastAssistant) return null;

  const parts = Array.isArray(lastAssistant.parts) ? lastAssistant.parts : [];
  const textParts = [];
  const toolCalls = [];
  let hasProductive = false;
  const filesModified = [];

  for (const part of parts) {
    const t = _partText(part);
    if (t) textParts.push(t);

    const classified = classifyOpencodePart(part);
    if (!classified) continue;

    if (PRODUCTIVE_TOOLS.has(classified.name)) {
      hasProductive = true;
      let fp = null;
      if (classified.name === "Edit" || classified.name === "Write") fp = classified.input.file_path;
      else if (classified.name === "NotebookEdit") fp = classified.input.notebook_path;
      else if (classified.name === "apply_patch") {
        const op = classified.input.operation;
        if (op && typeof op === "object" && typeof op.path === "string") fp = op.path;
      }
      if (fp) {
        fp = redactSensitive(fp);
        if (!filesModified.includes(fp)) filesModified.push(fp);
      }
    }

    const extracted = extractToolCall(classified.name, classified.input, classified.output);
    if (extracted !== null) toolCalls.push(extracted);
  }

  const assistantText = textParts.join("\n");
  if (!assistantText.trim() && toolCalls.length === 0 && !hasProductive) return null;

  return {
    assistant_text: assistantText.trim() ? assistantText : "",
    tool_calls: toolCalls,
    has_productive_action: hasProductive,
    files_modified: filesModified,
  };
}

// OpenCode V2 context() exposes projected messages as { type, content }.
export function extractV2AssistantTurn(messages) {
  if (!Array.isArray(messages)) return null;
  const lastUser = messages.findLastIndex((message) => message?.type === "user");
  const parts = messages.slice(lastUser + 1).filter((message) => message?.type === "assistant")
    .flatMap((message) => Array.isArray(message.content) ? message.content : [])
    .map((part) => part?.type === "tool" && typeof part.name === "string"
      ? { ...part, tool: part.name, state: { ...part.state,
        output: Array.isArray(part.state?.content)
          ? part.state.content.filter((item) => item?.type === "text" && typeof item.text === "string").map((item) => item.text).join("\n")
          : "" } }
      : part);
  return extractAssistantTurn([{ role: "assistant", parts }]);
}

export function extractTextFromParts(parts) {
  if (!Array.isArray(parts)) return "";
  const out = [];
  for (const part of parts) {
    const t = _partText(part);
    if (t) out.push(t);
  }
  return out.join("\n").trim();
}

export function buildWorkTraceMetadata(turnData) {
  const filesRead = [];
  const commands = [];
  const grepPatterns = [];
  const patchBodies = [];

  for (const call of turnData.tool_calls || []) {
    const tool = call.tool;
    if (tool === "Read") {
      const fp = call.file_path || "";
      if (fp && !filesRead.includes(fp)) filesRead.push(fp);
    } else if (tool === "Bash") {
      commands.push({
        cmd: call.command,
        exit_code: call.exit_code,
        output_tail: call.output_tail,
        failure_class: call.failure_class,
      });
    } else if (tool === "Grep") {
      const pattern = call.pattern || "";
      if (pattern && !grepPatterns.includes(pattern)) grepPatterns.push(pattern);
    } else if (tool === "apply_patch") {
      const entry = {};
      if ("body" in call) entry.body = call.body;
      if ("operation" in call) entry.operation = call.operation;
      if (Object.keys(entry).length) patchBodies.push(entry);
    }
  }

  const filesModified = turnData.files_modified || [];
  if (
    filesRead.length === 0 &&
    commands.length === 0 &&
    grepPatterns.length === 0 &&
    filesModified.length === 0 &&
    patchBodies.length === 0
  ) {
    return null;
  }

  const result = {
    files_read: filesRead,
    commands,
    grep_patterns: grepPatterns,
    has_productive_action: turnData.has_productive_action,
  };
  if (filesModified.length) result.files_modified = filesModified;
  if (patchBodies.length) result.patch_bodies = patchBodies;
  return result;
}

// --- misc helpers -----------------------------------------------------------


const WORK_REF_PREFIXES = ["slice/", "feat/", "feature/", "fix/", "bug/", "chore/", "demo/"];
const BASE_BRANCHES = new Set(["main", "master", "develop", "trunk", "head"]);
const MAX_WORK_REF_CWD = 4096;
const MAX_WORK_REF_FILE = 4096;
const MAX_WORK_REF_RECORD = 256 * 1024;
const MAX_WORK_REF_PARENTS = 64;
const GIT_PATH_ENV = [
  "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
  "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
  "GIT_CEILING_DIRECTORIES",
];
const WORKFLOW_START = "<!-- agent-workflow:start -->";
const WORKFLOW_END = "<!-- agent-workflow:end -->";

function unsafeFsStat(info) {
  return Boolean(info?.isSymbolicLink?.() || (info?.attributes & 0x400));
}

function safeDirectoryChain(directory) {
  const components = [];
  for (let current = directory;; current = path.dirname(current)) {
    components.push(current);
    if (path.dirname(current) === current) break;
  }
  for (const component of components.reverse()) {
    const info = fs.lstatSync(component);
    if (unsafeFsStat(info) || !info.isDirectory()) throw new Error("unsafe path component");
  }
}

function strictUtf8(buffer) {
  try { return new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(buffer); }
  catch { return null; }
}

function readBounded(file, maxBytes) {
  try {
    const before = fs.lstatSync(file);
    if (unsafeFsStat(before) || !before.isFile() || before.size > maxBytes) return null;
    const flags = fs.constants.O_RDONLY |
      (fs.constants.O_NOFOLLOW || 0) |
      (fs.constants.O_NONBLOCK || 0);
    const fd = fs.openSync(file, flags);
    try {
      const opened = fs.fstatSync(fd);
      const same = (left, right) =>
        left.isFile() &&
        left.dev === right.dev &&
        left.ino === right.ino &&
        left.size === right.size &&
        left.mtimeMs === right.mtimeMs;
      if (!same(opened, before)) return null;
      const buffer = Buffer.alloc(maxBytes + 1);
      const length = fs.readSync(fd, buffer, 0, buffer.length, 0);
      if (!same(fs.fstatSync(fd), opened)) return null;
      return length > maxBytes ? null : strictUtf8(buffer.subarray(0, length));
    } finally {
      fs.closeSync(fd);
    }
  } catch {
    return null;
  }
}

function localAbsolute(file) {
  return typeof file === "string" &&
    path.isAbsolute(file) &&
    !file.startsWith("//") &&
    !file.startsWith("\\\\");
}

function validWorkRefBranch(branch) {
  return Boolean(
    branch &&
    branch.length <= 1024 &&
    !branch.startsWith("/") &&
    !branch.startsWith(".") &&
    !branch.endsWith("/") &&
    !branch.endsWith(".") &&
    !branch.includes("//") &&
    !branch.includes("..") &&
    !branch.includes("@{") &&
    !/[\x00-\x20\x7f~^:?*\[\\]/.test(branch) &&
    branch.split("/").every((part) => part && !part.startsWith(".") && !part.endsWith(".lock"))
  );
}

function workRefState(cwd) {
  if (GIT_PATH_ENV.some((name) => process.env[name])) return null;
  if (typeof cwd !== "string" || !cwd || cwd.length > MAX_WORK_REF_CWD || !localAbsolute(cwd)) return null;
  let workspace;
  try {
    workspace = path.normalize(cwd);
    safeDirectoryChain(workspace);
  } catch { return null; }

  for (let i = 0; i < MAX_WORK_REF_PARENTS; i++) {
    try {
      const cwdStat = fs.lstatSync(workspace);
      if (unsafeFsStat(cwdStat) || !cwdStat.isDirectory()) return null;
    } catch (error) {
      if (error?.code !== "ENOENT") return null;
      const parent = path.dirname(workspace);
      if (parent === workspace) break;
      workspace = parent;
      continue;
    }
    const marker = path.join(workspace, ".git");
    let gitStat;
    try { gitStat = fs.lstatSync(marker); }
    catch (error) {
      if (error?.code !== "ENOENT") return null;
      const parent = path.dirname(workspace);
      if (parent === workspace) break;
      workspace = parent;
      continue;
    }
    if (unsafeFsStat(gitStat) || (!gitStat.isDirectory() && !gitStat.isFile())) return null;

    let gitDir = marker;
    if (gitStat.isFile()) {
      const pointer = readBounded(marker, MAX_WORK_REF_FILE);
      const match = pointer && /^gitdir: ([^\r\n]+)\r?\n?$/.exec(pointer);
      if (!match) return null;
      gitDir = path.resolve(path.dirname(marker), match[1]);
      if (!localAbsolute(gitDir)) return null;
    }
    try {
      safeDirectoryChain(gitDir);
      const head = path.join(gitDir, "HEAD");
      const headStat = fs.lstatSync(head);
      if (unsafeFsStat(headStat) || !headStat.isFile()) return null;
      const text = readBounded(head, MAX_WORK_REF_FILE);
      const match = text && /^ref: refs\/heads\/([^\r\n]{1,1024})\r?\n?$/.exec(text);
      if (!match || !validWorkRefBranch(match[1])) return null;
      return { root: workspace, branch: match[1], headPath: head, headText: text };
    } catch { return null; }
  }
  return null;
}

export function discoverWorkRefs(cwd) {
  if (process.platform === "win32") return { structuralRefs: [] };
  const metadata = buildWorkRefsMetadata(cwd);
  return { structuralRefs: metadata.pallium_work_refs || [] };
}

export function injectedWorkRef(discovery) {
  for (const ref of (discovery && discovery.structuralRefs) || []) {
    if (typeof ref !== "string") continue;
    if (ref && ref.length <= 128 && safeScopeValue(ref) !== null && !ref.includes("[REDACTED") && redactSensitive(ref) === ref && !WORK_REF_SECRET_RE.test(ref) && ref.toLowerCase().replace(/[\s_-]+/g, "-").replace(/^-+|-+$/g, "")) return ref;
  }
  return null;
}

export function buildWorkRefsMetadata(cwd, explicitRefs, discovery = null) {
  const explicit = Array.isArray(explicitRefs)
    ? explicitRefs.filter((value) => typeof value === "string")
    : [];
  const refs = discovery ? [...(discovery.structuralRefs || [])] : [];
  const state = discovery ? null : (process.platform === "win32" ? null : workRefState(cwd));
  if (state && !BASE_BRANCHES.has(state.branch.toLowerCase())) {
    const { root, branch } = state;
    refs.push(`git-branch:${branch}`);
    let slug = branch;
    for (const prefix of WORK_REF_PREFIXES) {
      if (slug.startsWith(prefix)) {
        slug = slug.slice(prefix.length);
        break;
      }
    }
    slug = slug.replaceAll("/", "-");
    try {
      const workflow = path.join(root, ".agent-workflow");
      const tasks = path.join(workflow, "tasks");
      for (const directory of [workflow, tasks]) {
        const info = fs.lstatSync(directory);
        if (unsafeFsStat(info) || !info.isDirectory()) throw new Error("unsafe workflow path");
      }
      const record = path.join(tasks, `${slug}.md`);
      const recordInfo = fs.lstatSync(record);
      if (unsafeFsStat(recordInfo) || !recordInfo.isFile()) throw new Error("unsafe record");
      if (path.dirname(fs.realpathSync(record)) !== fs.realpathSync(tasks)) throw new Error("escaping record");
      const text = readBounded(record, MAX_WORK_REF_RECORD);
      const start = text?.indexOf(WORKFLOW_START) ?? -1;
      if (start >= 0 && text.indexOf(WORKFLOW_END, start + WORKFLOW_START.length) > start) {
        refs.push(`agent-workflow:${slug}`);
      }
    } catch {}
    if (readBounded(state.headPath, MAX_WORK_REF_FILE) !== state.headText) refs.length = 0;
  }
  return (refs.length || explicit.length)
    ? { pallium_work_refs: refs.concat(explicit) }
    : {};
}

export function ocSourceId() {
  return "oc-" + crypto.randomUUID().replace(/-/g, "").slice(0, 12);
}

export function ocNativeMessageSourceId(role, sessionId, messageId) {
  if ((role !== "user" && role !== "assistant") || typeof sessionId !== "string" || !sessionId ||
      typeof messageId !== "string" || !messageId) return null;
  const digest = crypto.createHash("sha256")
    .update(JSON.stringify(["opencode-source/v1", role, sessionId, messageId]), "utf8")
    .digest("hex");
  return `oc-${role}-${digest}`;
}

export function nativeTurnId(value) {
  return typeof value === "string" && value.length > 0 && value.length <= 512 &&
    value === value.trim() && !/[\u0000-\u001f\u007f-\u009f]/u.test(value) ? value : null;
}

export function relayNameSnapshot(response, sessionRef, containerRef) {
  const session = response?.session;
  if (!session || session.runtime !== "opencode" || session.session_ref !== sessionRef ||
      session.container_ref !== containerRef || !Object.prototype.hasOwnProperty.call(session, "alias")) {
    return { relay_name: null, relay_attribution_state: "unavailable" };
  }
  if (session.alias === null) return { relay_name: null, relay_attribution_state: "unnamed" };
  if (typeof session.alias === "string" && /^[a-z0-9][a-z0-9_-]{0,31}$/.test(session.alias)) {
    return { relay_name: session.alias, relay_attribution_state: "named" };
  }
  return { relay_name: null, relay_attribution_state: "unavailable" };
}

// Short stable hash, used as an assistant-turn dedup key when a message has no id.
export function shortHash(text) {
  return crypto.createHash("sha256").update(String(text), "utf8").digest("hex").slice(0, 16);
}

const _IDE_TAG_RE = /<ide_(?:opened_file|selection)>[\s\S]*?<\/ide_(?:opened_file|selection)>/g;

export function stripIdeContext(text) {
  return String(text).replace(_IDE_TAG_RE, "").trim();
}

// Structural orientation query (branch tokens + changed-file stems), mirroring
// the Claude Code session_start hook so session-start candidates share lexical
// vocabulary with topical memory and clear the retrieval grounding gates on
// merit. Falls back to the generic phrase when there is no structural signal —
// which correctly abstains rather than injecting noise. See
// docs/specs/2026-06-27-injection-policy-abstention.md.
export const RETRIEVAL_FALLBACK_QUERY = "recent decisions, progress, and open tasks";
const _MAX_CHANGED_FILES = 8;
const _GENERIC_BRANCHES = new Set(["main", "master", "develop", "trunk", "head"]);

async function _gitOut(cwd, args, strip, signal) {
  const r = await _runGit(args, cwd, signal);
  _checkSignal(signal);
  if (!r.ok) return "";
  return strip ? r.stdout.trim() : r.stdout;
}

async function _branchTokens(cwd, signal) {
  const branch = await _gitOut(cwd, ["rev-parse", "--abbrev-ref", "HEAD"], true, signal);
  if (!branch || _GENERIC_BRANCHES.has(branch.toLowerCase())) return [];
  return branch.replace(/\//g, " ").replace(/-/g, " ").replace(/_/g, " ").split(/\s+/).filter(Boolean);
}

function _stem(p) {
  const base = path.basename(String(p));
  const ext = path.extname(base);
  return ext ? base.slice(0, -ext.length) : base;
}

async function _changedFileTokens(cwd, signal) {
  const paths = [];
  const status = await _gitOut(cwd, ["status", "--porcelain"], false, signal);
  for (const line of status.split(/\r?\n/)) {
    let p = line.length > 3 ? line.slice(3).trim() : "";
    if (p) {
      p = p.split("->").pop().trim().replace(/^"|"$/g, "");
      paths.push(p);
    }
  }
  const recent = await _gitOut(cwd, ["log", "-3", "--name-only", "--pretty=format:"], false, signal);
  for (const line of recent.split(/\r?\n/)) {
    const p = line.trim();
    if (p) paths.push(p);
  }
  const stems = [];
  const seen = new Set();
  for (const p of paths) {
    const stem = _stem(p);
    if (stem && !seen.has(stem)) {
      seen.add(stem);
      stems.push(stem);
    }
    if (stems.length >= _MAX_CHANGED_FILES) break;
  }
  return stems;
}

export async function deriveOrientationQuery(cwd, signal) {
  const tokens = [...await _branchTokens(cwd, signal), ...await _changedFileTokens(cwd, signal)];
  _checkSignal(signal);
  if (!tokens.length) return RETRIEVAL_FALLBACK_QUERY;
  return redactSensitive(tokens.join(" "));
}
