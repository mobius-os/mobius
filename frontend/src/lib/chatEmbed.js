// Protocol for the in-app agent-chat embed (capability A, design §1).
//
// A mini-app calls `window.mobius.chat({chatId?, ...})` (mobius-runtime.js)
// which mounts a nested iframe at `/shell/embed/chat`. The outer app sandbox
// makes both app and nested documents opaque (`event.origin === "null"`). The
// route is inert until it exchanges a one-use server capability delivered in
// memory by INIT; neither chat ids nor bearer material enter its URL.
//
// This module is the single source of truth for the postMessage shapes
// exchanged between the app frame (parent) and the embed frame (child).
// It is bundled into the shell (ChatEmbed.jsx imports it) and mirrored —
// NOT imported — by mobius-runtime.js, which is served verbatim from
// /public and so can't import a Vite-hashed /src module. The mirror is
// deliberately tiny (the NS prefix + the source/origin guard); keep the
// two in sync the way app-frame.html ↔ AppCanvas.jsx already do.
//
// Exact source-window and instance checks prevent accidental/spoofed routing in
// the browser. They are defense in depth only: null origin, window identity,
// correlation ids and a successful handshake are not server authorization.

// All embed messages carry this prefix. Greppable, and distinct from the
// app-frame protocol's `moebius:frame-*` / `moebius:nav-*` / `moebius:app-*`
// namespaces so a stray app-frame message can never be mistaken for an
// embed message even on the shared origin.
export const NS = 'moebius:chat-embed:'

// Child (embed frame) → parent (app frame).
export const READY = NS + 'ready' // embed mounted; carries the resolved chatId
export const MESSAGE_SENT = NS + 'message-sent' // a user turn was submitted
export const TURN_DONE = NS + 'turn-done' // the agent turn finished streaming
export const ERROR = NS + 'error' // the embed hit a load/stream error
export const HEIGHT = NS + 'height' // optional content height (see note below)
export const AUTH_EXPIRING = NS + 'auth-expiring' // parent should mint a new grant
export const BOOTSTRAP_READY = NS + 'bootstrap-ready' // child listener is installed

// Parent (app frame) → child (embed frame).
export const INIT = NS + 'init' // hand the embed its config + correlation id
export const GUIDANCE = NS + 'guidance' // update app-authored empty-state guidance
// The window's desktop decision, for a chat the shell itself shows
// ({ desktop: boolean }); INIT carries the first value. See isShellChatInstance.
export const DESKTOP = NS + 'desktop'

// In a chat shared with the owner she can ask the chat's agent, in this frame,
// or her own, which only the shell around the frame shows and starts
// (ChatShare/OwnAgent.jsx). The frame shows another Möbius's content, so it can
// ask to switch and hand over one draft when the shell did; it never starts her
// agent or learns what it does. OWN_AGENT carries { picked, opening, failed }
// and, switching back, the `draft` she had typed. `together` asks to switch for
// a task for every agent there (ChatShare/SharedTask.jsx); SHARED_TASK says that
// something about such a task moved, so the shell asks its own server about it.
export const PICK_OWN_AGENT = NS + 'pick-own-agent' // child → parent: { together }
export const SHARED_TASK = NS + 'shared-task' // child → parent
export const OWN_AGENT_DRAFT = NS + 'own-agent-draft' // child → parent: { draft }, '' for none
export const OWN_AGENT = NS + 'own-agent' // parent → child

export const EMBED_GUIDANCE_MAX_LENGTH = 300

export function sanitizeEmbedGuidance(value) {
  if (typeof value !== 'string') return null
  const guidance = value.trim()
  return guidance ? guidance.slice(0, EMBED_GUIDANCE_MAX_LENGTH) : null
}

// A project's chats (a member's own, or one shared with the project) open in
// this frame under this embed id, so their instance ids begin with it. The
// frame then draws them as the owner's project chats look, starting with the
// new-chat greeting.
export const PROJECT_CHAT_EMBED_ID = 'project-guest'

// A chat someone shared with the owner, open in a tab of her own Möbius.
export const RECEIVED_CHAT_EMBED_ID = 'received-chat'

// A shared chat opened by its guest in a browser (`/join-chat`), whose grants
// come from the guest's chat-only pass (routes/chat_shares).
export const CHAT_GUEST_EMBED_ID = 'chat-guest'

export function isReceivedChatInstance(instanceId) {
  return typeof instanceId === 'string' && instanceId.startsWith(`${RECEIVED_CHAT_EMBED_ID}:`)
}

export function isProjectChatInstance(instanceId) {
  return typeof instanceId === 'string' && instanceId.startsWith(`${PROJECT_CHAT_EMBED_ID}:`)
}

// The chats the shell shows as its own, a project's and a received one: drawn
// at the shell's desktop density and reading sizes, not as an app's bare
// sheet. Only how the chat looks; the server-verified session alone decides
// what it may do. The shell is desktop by its WINDOW width, and this frame sits
// beside a sidebar, so the page around it sends its decision (INIT's `desktop`,
// then DESKTOP on every change) and the frame follows that, not its own width.
export function isShellChatInstance(instanceId) {
  return isProjectChatInstance(instanceId) || isReceivedChatInstance(instanceId)
}

// The browser refuses focus inside a sandboxed frame until the page around it
// has focused the frame, which it does once the frame is ready. A press in the
// frame before that is the person choosing where the cursor goes.
export function whenFrameHasFocus(run, frame = window) {
  if (frame.document.hasFocus()) { run(); return }
  const wait = new AbortController()
  const { signal } = wait
  frame.addEventListener('focus', () => { wait.abort(); run() }, { signal })
  frame.addEventListener('pointerdown', () => wait.abort(), { signal, capture: true })
}

// Context protocol (send-time app state injection).
//
// Before the child submits a user message it posts CONTEXT_REQUEST to the
// parent. The parent calls opts.getContext() if provided and posts
// CONTEXT_RESPONSE back. The child waits for a short bounded window then sends
// regardless — the protocol is best-effort, never an unbounded send blocker.
export const CONTEXT_REQUEST = NS + 'context-request'  // child → parent: {nonce}
export const CONTEXT_RESPONSE = NS + 'context-response' // parent → child: {nonce, context}
// Two opaque-frame postMessage hops can exceed one animation frame on a busy
// device/CI worker. 250ms remains imperceptible on the exceptional no-response
// path while avoiding silent context loss under ordinary main-thread pressure.
export const CONTEXT_RESPONSE_TIMEOUT_MS = 250

// Why no height relay by default: the design (§1.2) calls for a
// FIXED-HEIGHT panel — ChatView owns its own scroll + spacer, and
// relaying height across three frames invites layout thrash and feedback
// loops. HEIGHT is defined so an app that genuinely wants to size to
// content can opt in, but the runtime helper does not wire it unless
// asked. Keeping the type here (rather than inventing it ad hoc later)
// means the namespace stays closed and greppable.

// True when `event` has an explicitly allowed origin, exact source and our
// namespace/correlation id. Opaque frames report "null". `expectedSource` is the specific
// window we expect to hear from (the embed's contentWindow on the parent
// side; `window.parent` on the child side). This is a routing guard —
// callers should treat anything that fails it as not-ours and ignore it,
// NOT as an error. Server authorization never depends on this predicate.
export function isEmbedMessage(event, { origin, origins, expectedSource, instanceId }) {
  const allowedOrigins = origins || (origin ? [origin] : [])
  if (!event || !allowedOrigins.includes(event.origin)) return false
  if (expectedSource && event.source !== expectedSource) return false
  const msg = event.data
  if (!msg || typeof msg !== 'object') return false
  if (typeof msg.type !== 'string' || !msg.type.startsWith(NS)) return false
  // instanceId correlates a specific embed mount to its specific caller,
  // so two embeds opened by the same app (or one app reloaded) can't
  // cross-talk. Absent on the very first READY handshake the parent uses
  // to LEARN the instanceId? No — the parent mints the instanceId and
  // sends it in INIT, so every reply already carries it. We require it.
  if (instanceId && msg.instanceId !== instanceId) return false
  return true
}

// Event bus for the embed handle (`window.mobius.chat(...).on(event, cb)`).
// The four embed events split into two kinds:
//   - one-shot lifecycle: 'ready' and 'error' fire at most once per mount,
//     but the child posts its mount-time READY before the app (which only
//     gets the handle AFTER `await chat(...)`) can attach a listener — so a
//     handler registered "right after the await" would miss it. These are
//     made STICKY: the latest detail is recorded, and a late `on('ready'|
//     'error', cb)` replays it synchronously on registration.
//   - repeatable: 'message-sent' and 'turn-done' fire once per turn. They are
//     NOT sticky — replaying a past one to a late listener would double-fire.
// Mirrored (not imported) by mobius-runtime.js's makeChat, which can't import
// this /src module; keep the two in sync.
const STICKY_EVENTS = new Set([
  NS + 'ready',
  NS + 'error',
  'ready',
  'error',
])

export function makeEmitter() {
  const listeners = Object.create(null)
  // Latest detail for sticky events only, so a late on() can replay it.
  const lastEmit = Object.create(null)

  function emit(name, detail) {
    if (STICKY_EVENTS.has(name)) lastEmit[name] = detail
    const cbs = listeners[name]
    if (!cbs) return
    for (const cb of cbs) {
      try {
        cb(detail)
      } catch (e) {}
    }
  }

  function on(name, cb) {
    if (typeof cb !== 'function') return
    ;(listeners[name] || (listeners[name] = [])).push(cb)
    // Replay a one-shot lifecycle event that already fired, so a handler
    // attached after the embed's mount-time READY still observes it.
    if (STICKY_EVENTS.has(name) && Object.prototype.hasOwnProperty.call(lastEmit, name)) {
      try {
        cb(lastEmit[name])
      } catch (e) {}
    }
  }

  return { emit, on }
}

// A refresh exchange is a two-session handoff: failure must not tear down the
// still-valid session/UI. Initial authorization has no prior authority and
// therefore remains blank and fail-closed.
export function retainEmbedSessionAfterExchangeFailure(hadAuthorizedSession) {
  return hadAuthorizedSession === true
}
