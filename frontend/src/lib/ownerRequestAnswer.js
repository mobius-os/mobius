/* `chat.owner-requests.answer`: an app asks the owner's own shell to show one
   open owner request of another chat (a question or an approval) on the
   chat's own card, in a sheet over the app. The owner's tap in that sheet
   answers it through the chat's ordinary answer route with the owner's own
   session; the app never answers, never holds the owner's token, and learns
   only how the sheet ended. The chat access check and the request's exact id
   and revision stay the authority boundary (owner_input_requests.offered). */
import { isShellLinkId } from './notificationTarget.js'

export const OWNER_REQUEST_ANSWER = 'chat.owner-requests.answer'

// How the sheet ended, the only thing the app hears back.
export const ANSWERED = 'answered' // the owner submitted an answer here and the server took it
export const DISMISSED = 'dismissed' // the owner closed the sheet without answering
export const STALE = 'stale' // the owner's Submit found the request closed or unreadable since the sheet opened
export const NOT_FOUND = 'not_found' // no such chat, or no open request with that id
export const REFUSED = 'refused' // a restart or secret, or the server refused the owner's answer

// Asked only in the chat itself: a restart is pressed beside its own record,
// and a secret's values go to its sealed form.
const CHAT_ONLY_KINDS = new Set(['restart', 'secret'])
const REQUEST_ID_RE = /^[A-Za-z0-9_.:-]{1,128}$/
const MAX_SUGGESTED_CHARS = 200
const INPUT_KEYS = new Set(['chatId', 'requestId', 'revision', 'suggested'])

function capabilityError(name, code, message) {
  return Object.assign(new Error(message), { name, code })
}

/** The app's request, narrowed: `{chatId, requestId, revision, suggested}`
 *  with `revision` and `suggested` null when not given. Throws a TypeError
 *  (`invalid_request`) for anything else. */
export function readOwnerRequestAnswerInput(input) {
  const unknown = Object.keys(input || {}).filter(key => !INPUT_KEYS.has(key))
  if (unknown.length) throw new TypeError(`Unknown input: ${unknown.sort().join(', ')}.`)
  const { chatId, requestId, revision = null, suggested = null } = input || {}
  if (!isShellLinkId(chatId)) throw new TypeError('chatId must be a chat id.')
  if (typeof requestId !== 'string' || !REQUEST_ID_RE.test(requestId)) {
    throw new TypeError('requestId must be the id of one of the chat’s open requests.')
  }
  if (revision !== null && !(Number.isInteger(revision) && revision > 0)) {
    throw new TypeError('revision must be a positive whole number.')
  }
  if (suggested !== null && (typeof suggested !== 'string' || !suggested.trim()
      || suggested.length > MAX_SUGGESTED_CHARS)) {
    throw new TypeError(`suggested must be an option label of at most ${MAX_SUGGESTED_CHARS} characters.`)
  }
  return { chatId, requestId, revision, suggested: suggested === null ? null : suggested.trim() }
}

/**
 * What the sheet can offer for `requestId` in `chat` (the chat's detail, or
 * null when the owner cannot read it): `{outcome}` when nothing is shown, or
 * `{request, stale}`, the request as the chat's card draws it now and whether
 * its revision differs from the one the app saw (`revision`, when given).
 */
export function ownerRequestOffer(chat, { requestId, revision = null }) {
  const request = (Array.isArray(chat?.owner_requests) ? chat.owner_requests : [])
    .find(entry => entry?.id === requestId)
  if (!request) return { outcome: NOT_FOUND }
  if (CHAT_ONLY_KINDS.has(request.kind)) return { outcome: REFUSED }
  return { request, stale: revision !== null && request.revision !== revision }
}

/** Whether the shell's own document holds a live user gesture: a tap in the
 *  app frame activates every ancestor document too. Null where the browser
 *  cannot tell, which never blocks. */
export function shellUserActivation(nav = globalThis.navigator) {
  const activation = nav?.userActivation
  return activation && typeof activation.isActive === 'boolean' ? activation.isActive : null
}

/**
 * The one answer sheet a shell document may show. The sheet is modal to the
 * whole document (its focus trap makes everything else inert), while each app
 * pane has its own capability host, so a second pane's request must wait here
 * rather than stack a second modal that neither could operate. `take()`
 * returns the release for the slot, or null while another request holds it.
 * `held()` and `subscribe(listener)` let the shell's other document-modal
 * sheets (an app's credits payment, in any pane) wait while it is held, from
 * the app's ask through the chat read and the sheet's loading.
 */
export function createOwnerRequestAnswerSlot() {
  let holder = null
  const listeners = new Set()
  const changed = () => { for (const listener of [...listeners]) listener() }
  return {
    take() {
      if (holder) return null
      const held = {}
      holder = held
      changed()
      return () => {
        if (holder !== held) return
        holder = null
        changed()
      }
    },
    held: () => holder !== null,
    subscribe(listener) {
      listeners.add(listener)
      return () => { listeners.delete(listener) }
    },
  }
}

/** The shell document's one answer slot, shared by every app pane. */
export const documentAnswerSlot = createOwnerRequestAnswerSlot()

/**
 * The shell's provider. `isOwnerShell()` says whether this canvas is the
 * owner's own shell (never a shared browser or an embedded block);
 * `readChat(chatId)` resolves the chat's detail or null when it is not
 * readable; `present(offer, finish)` draws the sheet for
 * `{chatId, chatTitle, request, stale, suggested}` and returns a function
 * that takes it down without an outcome; the sheet calls `finish(outcome)`
 * once. One sheet per document (`slot`), held from before the chat is read
 * until the request settles or is aborted: another request meanwhile, from
 * this pane or any other, is `busy`.
 */
export function createOwnerRequestAnswerProvider({
  isOwnerShell = () => false,
  hasUserActivation = shellUserActivation,
  readChat,
  present,
  slot = documentAnswerSlot,
} = {}) {
  return {
    version: 1,
    exclusive: true,
    onDeactivate: 'cancel',
    open({ input, channel }) {
      const asked = readOwnerRequestAnswerInput(input)
      if (!isOwnerShell() || typeof readChat !== 'function' || typeof present !== 'function') {
        throw capabilityError('NotSupportedError', 'unavailable',
          'Answering a chat’s requests from an app works only in your own Möbius.')
      }
      if (hasUserActivation() === false) {
        throw capabilityError('NotAllowedError', 'denied',
          'Ask from the owner’s tap: the sheet opens only in answer to one.')
      }
      const release = slot.take()
      if (!release) {
        throw capabilityError('InvalidStateError', 'busy',
          'A chat’s request is already showing over an app. Answer or close it first.')
      }
      let settled = false
      let takeDown = null
      const finish = outcome => {
        if (settled) return
        settled = true
        takeDown = null
        release()
        channel.result({ outcome })
      }
      void (async () => {
        let chat
        try {
          chat = await readChat(asked.chatId)
        } catch {
          if (!settled) {
            settled = true
            release()
            channel.error(capabilityError('NetworkError', 'unavailable',
              'Möbius could not read that chat just now. Try again.'))
          }
          return
        }
        if (settled) return
        const offer = ownerRequestOffer(chat, asked)
        if (offer.outcome) return finish(offer.outcome)
        takeDown = present({
          chatId: asked.chatId,
          chatTitle: typeof chat?.title === 'string' ? chat.title : '',
          request: offer.request,
          stale: offer.stale,
          // A suggestion was made for the wording the app saw, never for a
          // rewording it has not read.
          suggested: offer.stale ? null : asked.suggested,
        }, finish)
      })()
      return {
        control(action) {
          if (action !== 'cancel' || settled) return
          settled = true
          const close = takeDown
          takeDown = null
          release()
          close?.()
          channel.error(capabilityError('AbortError', 'aborted', 'The answer sheet was closed.'))
        },
      }
    },
  }
}
