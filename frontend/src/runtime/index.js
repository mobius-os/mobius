// Shared mini-app runtime — exposes `window.mobius` to apps running in the
// opaque app frame. Both the workspace and the installed standalone host use
// AppCanvas to mount that same frame. Imported at an absolute path
// (`/mobius-runtime.js`) from `/api/apps/{id}/frame`. It lives in `public/`,
// so Vite copies it to the build root and Workbox precaches it
// (content-revisioned per deploy → fresh online, available offline).
//
// Purpose: let offline-capable apps (offline_capable flag, Tier 3)
// persist AND read through a network outage. Writes go to /api/storage; when
// offline or the request fails, they queue in IndexedDB (the outbox) and flush
// when the connection returns. Reads are read-through: an online get() mirrors
// the value into IndexedDB so a later offline get() serves the last-known
// value (overlaid with any pending write — read-your-writes). This is the
// SAME runtime for both entry points because both mount the same opaque frame.
//
// API — intentionally small; grow it when a real app needs more. Reads/writes
// are TYPED: pick the method for your data shape (json is the default). A read
// of the wrong type for a path throws a clear error rather than corrupting:
//   window.mobius.appId
//   window.mobius.online                          -> probed reachability verdict (the shell's /api/health probe forwarded by AppCanvas; navigator.onLine is only the initial seed)
//   window.mobius.visible                         -> true only while the shell shows this frame AND the document is not hidden
//   window.mobius.onVisibilityChange(cb)          -> unsubscribe fn; cb(boolean) now and on every change (pause polling while false)
//   window.mobius.storage.get(path)               -> JSON value | null  (offline-capable, SWR)
//   window.mobius.storage.set(path, data)         -> {synced} | {queued}
//   window.mobius.storage.getText(path)           -> string | null      (offline-capable, SWR)
//   window.mobius.storage.setText(path, str, opts?)-> {synced} | {queued}   opts.contentType
//   window.mobius.storage.getBlob(path)           -> Blob | null        (offline, cache-first)
//   window.mobius.fileExport.save(path, name?)    -> Promise<boolean> (shell-confirmed own-file download)
//   window.mobius.ownerGrant.request(action, scope?, body?) -> Promise<boolean> (shell-confirmed; false = cancelled)
//   window.mobius.modelControls.open()           -> Promise<boolean>; the shell's sheet of the owner's controls for the models this app provides (picker visibility, background tasks). Resolves when it closes; re-read what you show then
//   window.mobius.keys.showRequestIn(element, key) -> unmark fn; Möbius draws its own card for the app's request for `key` there instead of in a dialog (keySpots.js)
//   window.mobius.storage.setBlob(path, blob, opts?)-> {synced} | {queued}  opts.contentType; <=25 MiB
//   window.mobius.storage.remove(path)            -> {synced} | {queued}   (removing an absent path is synced)
//     set/setText/setBlob/remove reject with DurableWriteError{code:'dead_letter', status} when the server refuses the write;
//     {queued} is not known to be accepted by the server: saved on this device only, replaced by a newer write on the path
//     that reports its own outcome, or its receipt is gone.
//   window.mobius.storage.list(prefix, opts?)     -> entries[]  (best-known compatibility view)
//     opts.includeContent adds `content` to small JSON file entries in the
//     server's bounded listing response; exceptional entries remain metadata-only.
//   window.mobius.storage.listWithStatus(prefix, opts?)
//     -> {entries, complete, source, updatedAt}; complete=false means the
//     offline result was derived from only the paths this device has seen.
//   window.mobius.storage.subscribe(path, cb)     -> unsubscribe fn (cb(json value))
//   window.mobius.storage.subscribeText(path, cb) -> unsubscribe fn (cb(string))
//   window.mobius.storage.subscribeBlob(path, cb) -> unsubscribe fn (cb(Blob); app revokes object URLs)
//   window.mobius.storage.pendingCount()          -> Promise<number>
//   window.mobius.storage.getWithVersion(path, kind?) -> {value, version}   online: authoritative server value + its ETag; offline: queued overlay + offline:true
//   window.mobius.storage.durableWrite(path, data, opts?) -> {durability, path, writeId, version?}
//   window.mobius.storage.onConflict(cb)             -> unsubscribe fn; app owns merge/recovery
//   window.mobius.storage.conflictContextItems(value) -> ordered opaque intents retained through coalescing
//   window.mobius.runtimeFeatures.idleDocument    -> true when null/empty useDocument paths are idle
//   window.mobius.onActivity(cb)                  -> unsubscribe fn; cb() when Möbius sees new activity for this app (refresh now)
//     opts.ifMatch=version makes it a CONDITIONAL write; a 412 rejects with DurableWriteError{code:'conflict', retryable:true}.
//     CAS a file with several writers (agent + cron + UI): getWithVersion -> merge -> durableWrite({ifMatch:version}); on a
//     'conflict' error re-read + retry (the app owns its merge; the runtime does NOT retry for you). See building-apps.md.
//     A write that left the queue but whose result was lost rejects with code:'unconfirmed': re-read before saving again.
//   window.mobius.chat({mount, chatId?, picker?, ...}) -> Promise<handle>
//     Embeds the real agent chat (ChatView) in a nested iframe inside
//     `mount`. handle.on('ready'|'message-sent'|'turn-done'|'error', cb),
//     handle.setGuidance(text), and handle.destroy(). See the
//     "Agent-chat embed" block below.
//   window.mobius.nav.open(label, onBack)        -> { ready, outcome, close }
//     Restoration never moves focus. Reusing a retired slot can proceed in a
//     promoted, visible background pane; new history entries wait for focus,
//     leaving ready/outcome pending without an ownership timeout.
//     outcome distinguishes host ownership from request failures; see
//     building-apps.md.
//   window.mobius.nav.setLocation(value)         -> reports the app's current place
//     (JSON, <= 4 KiB as UTF-8; null clears) for its next frame.
//   window.mobius.nav.location                   -> the place this app's previous
//     frame reported (code update, eviction, crash or shell reload) or the
//     latest setLocation value; null when there is none.
//   window.mobius.immersive.toggle() / set(hidden) -> hides/shows the Möbius top
//     bar so an app with its own header takes the full pane (no two toolbars).
//     .hidden getter, .subscribe(cb), and .holdToToggle(el) (long-press an
//     element — e.g. the app's own logo — to toggle). Sessional; standalone
//     ignores it. See src/lib/immersive.js + AppCanvas.jsx.
//     set(true, { mode: 'menu' }) keeps a shell-owned drawer button in the
//     top-left of a compact app header. Subscribe with (hidden, appliedMode)
//     to check whether the workspace accepted 'menu' before combining chrome.
//   window.mobius.capabilities.available(name, version?)
//   window.mobius.capabilities.open(name, input)  -> capability session
//     session.ready, session.result, session.on(event, cb), finish(), cancel()
//   window.mobius.capabilities.invoke(name, input, {signal?}) -> one-shot result
//   window.mobius.live.join(room, {public?, name?, max?}) -> room handle; see live.js for the full contract
//     room.send(data, to?), room.onMessage(({from, role, data}) => ...), room.onPresence(members => ...),
//     room.onStatus(status => ...), room.sync(), room.close(); room.status/error/you/members.
//     Roles ('owner' | 'guest') are server-asserted. Rooms are private (owner frames only)
//     unless joined with {public: true}; a public room admits guests only while an owner frame hosts it.
//   window.mobius.projects.list()                    -> projects created by this app
//   window.mobius.projects.create({templateId,name}) -> create and open a native project
//   window.mobius.projects.open(projectId)           -> open one of this app's projects
//   window.mobius.projects.browse()                  -> open the Projects directory
//
// "No walls": this runtime is the easy DEFAULT, not a cage. In the default
// shell mount the app has an opaque origin, so IndexedDB/OPFS/SQLite-wasm are
// unavailable and this scoped runtime is the durable storage path. A future
// reviewed per-app-origin mode can add those APIs without restoring shell-origin
// privilege; an app may always talk to its own backend through scoped routes.
//
// Storage conflict policy: last-write-wins at the path granularity. The newest
// PUT/DELETE for a path supersedes any earlier value — enforced by coalescing
// those state operations in the outbox and routing all server writes through
// the single outbox-lock-serialized drain, so a stale queued op can never replay
// over a newer value. Opaque conflictContext intents from conditional writes are
// retained in order inside the coalesced op; apps consume the ordered list via
// conflictContextItems() and still own all domain merge policy. Signals are
// events rather than path state and explicitly
// do NOT coalesce. An app that needs per-record LWW stores one file per record
// (…/items/<uuid>.json) so concurrent edits to different records don't
// clobber each other. CRDTs are out of scope (overkill for single-owner
// personal apps).
//
// Smells: see the block at the bottom of this file.


import { DurableWriteError, createUseDocument, makeStorage } from './storage.js'
import { makeSignal } from './signal.js'
import { makeChat } from './chat.js'
import { makeNav, makeSplit } from './navigation.js'
import { makeCapabilities } from './capabilities.js'
import { makeImmersive } from './immersive.js'
import { makeClipboard } from './clipboard.js'
import { makeFileExport } from './fileExport.js'
import { makeOwnerGrant } from './ownerGrant.js'
import { makeModelControls } from './modelControls.js'
import { makeKeys } from './keySpots.js'
import { makeProjects } from './projects.js'
import { makeVisibility } from './visibility.js'
import { liveTokenMatchesRuntime, makeLive } from './live.js'
import { tokenMatchesRuntime } from './token.js'
import { makeActivity } from './activity.js'

export * from './storage.js'
export * from './signal.js'
export * from './chat.js'
export * from './navigation.js'
export * from './capabilities.js'
export * from './immersive.js'
export * from './projects.js'
export * from './visibility.js'
export * from './activity.js'
export * from './live.js'


// ── P1-A: probed-online reactive backing ─────────────────────────────────────
// window.mobius.online returns this value (seeded from navigator.onLine).
// AppCanvas posts `moebius:online-status` whenever the trusted host's probed
// reachability verdict changes; the listener below updates _online and
// notifies subscribers.
//
// Kept in a deliberately-delimited block so concurrent worktree merges stay
// clean — edits to this runtime should land near existing connectivity code.
// ─────────────────────────────────────────────────────────────────────────────
let _online = typeof navigator !== 'undefined' ? navigator.onLine : true
const _onlineListeners = new Set()
// After AppCanvas posts its first probed verdict (on iframe load, then on every
// change) the /api/health probe is the SOLE authority for connectivity. The raw
// navigator online/offline events are only a pre-probe seed: navigator.onLine
// reads 'true' on captive portals and dead LANs, so letting it keep driving
// _online after a probe verdict has landed would let a false 'online' override a
// correct offline verdict (and the reverse) — the two drivers silently contradict.
let _probedVerdictReceived = false

function _setOnline(next) {
  if (next === _online) return
  _online = next
  for (const cb of [..._onlineListeners]) {
    try { cb(next) } catch (e) {}
  }
}

// Seed connectivity from raw browser events ONLY until the first probed verdict.
function _seedOnline(next) {
  if (_probedVerdictReceived) return
  _setOnline(next)
}

// Listen for the probed verdict from AppCanvas.
if (typeof window !== 'undefined') {
  window.addEventListener('message', (e) => {
    if (e.origin !== window.location.origin) return
    const msg = e.data
    if (!msg || typeof msg !== 'object') return
    if (msg.type === 'moebius:online-status' && typeof msg.online === 'boolean') {
      _probedVerdictReceived = true
      _setOnline(msg.online)
    }
  })
  // Pre-probe seed only (see _seedOnline): inert once a probed verdict lands.
  window.addEventListener('online', () => _seedOnline(true))
  window.addEventListener('offline', () => _seedOnline(false))
}
// ─────────────────────────────────────────────────────────────────────────────

// One per document: frame visibility belongs to the iframe, not to an init()
// identity, so a re-init keeps the same verdict and subscribers.
const _visibility = typeof window !== 'undefined'
  ? makeVisibility({ win: window, doc: typeof document !== 'undefined' ? document : null })
  : makeVisibility()

// One per document: the shell nudges the iframe, not an init() identity, so a
// re-init keeps the same listeners.
const _activity = makeActivity({ win: typeof window !== 'undefined' ? window : null })

// ── Host capability sessions ────────────────────────────────────────────────
// Opaque app frames cannot use every origin-bound browser API directly. This
// broker exposes one transport for every shell-owned operation instead of
// growing one postMessage dialect per feature.
//
// A capability is independently versioned and declared in the reviewed app
// contract. open() returns immediately so callers can cancel even while a
// browser permission prompt is pending. Every session has the same lifecycle:
// ready -> zero or more named events -> result/error, with generic controls.
let _runtimeContext = null

// App bundles embed the runtime that was present when they were compiled. A
// small explicit feature map lets an app adopt a new runtime contract without
// guessing from a platform version or breaking when an app update lands before
// the matching platform update. Additive booleans keep the check cheap and
// preserve old locally-modified app bundles: an absent key simply means the app
// should keep its legacy fallback.
export const runtimeFeatures = Object.freeze({
  appActivity: true,
  authoritativeVersionedReads: true,
  frameVisibility: true,
  immersiveMenu: true,
  idleDocument: true,
  liveRooms: true,
  modelControls: true,
  navLocation: true,
  projects: true,
  settingsUpdates: true,
})

export function init({
  appId, appInstanceId = null, getToken, capabilityContract = null, navLocation = null,
  waitForNavigationReady = false, frameVisible,
}) {
  // The frame host's latest verdict, which may predate this module's listener.
  _visibility.setFrameVisible(frameVisible)
  const identityKey = `${String(appId)}:${appInstanceId || 'legacy'}`
  if (_runtimeContext && _runtimeContext.identityKey === identityKey) {
    // Hosts may replace their token broker after a refresh. Keep one runtime and
    // one listener set, but route future requests through the newest function.
    _runtimeContext.tokenRef.current = getToken
    _runtimeContext.capabilities?._updateDeclarations(capabilityContract?.runtime || {})
    return _runtimeContext.api
  }
  if (_runtimeContext) {
    _runtimeContext.signal?._destroy?.()
    _runtimeContext.storage?._destroy?.()
    _runtimeContext.capabilities?._destroy?.()
    _runtimeContext.projects?._destroy?.()
    _runtimeContext.chat?._destroy?.()
    _runtimeContext.fileExport?._destroy?.()
    _runtimeContext.ownerGrant?._destroy?.()
    _runtimeContext.modelControls?._destroy?.()
    _runtimeContext.keys?._destroy?.()
    _runtimeContext.live?._destroy?.()
  }

  const tokenRef = { current: getToken }
  const scopedToken = async (options) => {
    const token = await tokenRef.current(options)
    return tokenMatchesRuntime(token, appId, appInstanceId) ? token : null
  }
  const storage = makeStorage({
    appId,
    appInstanceId,
    getToken: scopedToken,
    isOnline: () => _online,
  })
  const signal = makeSignal(appId, storage, appInstanceId)
  const capabilities = makeCapabilities({
    declarations: capabilityContract?.runtime || {},
    visibility: _visibility,
  })
  const projects = makeProjects()
  // Live rooms also serve the public page, whose frame holds a public-app
  // token for this app; liveTokenMatchesRuntime admits exactly that besides
  // the frame's own app token.
  const liveToken = async (options) => {
    const token = await tokenRef.current(options)
    return liveTokenMatchesRuntime(token, appId, appInstanceId) ? token : null
  }
  const live = makeLive({ appId, getToken: liveToken })
  const chat = makeChat({ appId, getToken: scopedToken, storage })
  const fileExport = makeFileExport()
  const ownerGrant = makeOwnerGrant()
  const modelControls = makeModelControls()
  const keys = makeKeys()
  const api = {
    appId,
    // Returns the probed reachability verdict (not raw navigator.onLine).
    // AppCanvas forwards the trusted host's /api/health probe result.
    get online() { return _online },
    // Subscribe to online/offline changes. `cb(boolean)` fires immediately
    // with the current value and again whenever the value changes.
    // Returns an unsubscribe function (call it on component unmount).
    onOnlineChange(cb) {
      if (typeof cb !== 'function') return () => {}
      _onlineListeners.add(cb)
      try { cb(_online) } catch (e) {}
      return () => { _onlineListeners.delete(cb) }
    },
    // False while the shell keeps this frame mounted but out of sight, or while
    // the browser tab itself is hidden. Pause polling and animation when false.
    get visible() { return _visibility.visible },
    onVisibilityChange: _visibility.onVisibilityChange,
    // Fires when Möbius sees new activity for this app (a notification or an
    // unread-badge change). Refresh immediately; keep polling as the fallback.
    onActivity: _activity.onActivity,
    storage,
    DurableWriteError,
    durableWrite: storage.durableWrite,
    onDeadLetter: storage.onDeadLetter,
    onConflict: storage.onConflict,
    runtimeFeatures,
    // useDocument is a React hook, so it must run on the APP's React instance.
    // The runtime is deliberately React-free (and headless-testable), and no
    // host sets window.React, so a self-binding window.mobius.useDocument would
    // throw. Expose the factory instead: apps bind it once at module top with
    // the React they already import — `const useDocument =
    // window.mobius.createUseDocument(React)`.
    createUseDocument: (React) => createUseDocument(storage, React),
    signal,
    capabilities,
    chat,
    nav: makeNav({ location: navLocation, waitForNavigationReady }),
    split: makeSplit(),
    immersive: makeImmersive({ appId }),
    clipboard: makeClipboard(),
    fileExport,
    ownerGrant,
    modelControls,
    keys,
    projects,
    live,
  }
  window.mobius = api
  _runtimeContext = { identityKey, tokenRef, storage, signal, capabilities, projects, chat, fileExport, ownerGrant, modelControls, keys, live, api }
  storage._drain()    // flush anything left from a previous offline session
  storage._drainSignals() // independently flush retained telemetry
  // Ask for durable storage so the offline mirror + queued blob writes survive
  // storage pressure. The opaque frame and trusted host share the origin's
  // quota even though app code cannot access host state. Best-effort.
  try {
    if (navigator.storage && navigator.storage.persist) {
      navigator.storage.persisted().then((p) => p || navigator.storage.persist()).catch(() => {})
    }
  } catch (e) {}
  return api
}

// # Smells / notes
// - RESOLVED (2026-06-01): get() now has an offline read path via the
//   read-through cache store (mirror-on-online-read, serve-offline, overlay
//   pending writes). The old "returns null offline" smell is gone.
// - The cache mirror is owner-scoped data; it lives in the shared
//   `mobius-outbox` IndexedDB (the `cache` store). client.js wipeSwCaches on
//   logout clears `mobius-*` CacheStorage but the OUTBOX/CACHE IndexedDB is a
//   separate DB — confirm logout also deletes it (delOutboxDb handles the
//   outbox DB; the cache store rides the same DB, so it's covered).
// - AppCanvas provides the refreshable app-token broker for both workspace and
//   standalone entry points. Runtime fetches retry one 401 through
//   getToken({forceRefresh:true});
//   queued writes remain intact if refresh is temporarily offline.
// - setBlob enforces a per-blob size cap (MAX_BLOB_BYTES) BEFORE any IDB/outbox
//   write, but the read-through cache has NO total-size eviction yet. A true LRU
//   needs a lastAccessed field + index the cache store lacks (cacheGet never
//   writes on read), and write-time eviction would drop hot entries — so the
//   eviction policy is deliberately deferred (filed under .pm/083). Fine at
//   personal-app scale; revisit if a blob-heavy app pressures the origin quota.
// - listWithStatus() persists complete server membership snapshots and overlays
//   queued writes. Without a complete snapshot it returns useful derived paths
//   with complete:false, so apps cannot mistake a partial cache for an empty
//   collection. list() is the entries-only compatibility view.
