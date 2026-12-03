/* The owner-requests panel's model: one pure view of the chat's open requests and one reducer for what the owner does and what the network answers. */
import { ownerInputAsked } from './toolActivityLabel.js'
import { toolBlockFailed } from './toolResultFormat.js'

// The chat's open requests (`owner_requests`) are the server's projection;
// `local` is this tab's part: drafts, the files attached to them (`files`,
// the upload chips, each grouped by its request id), what it sent or pressed,
// and refusals.
// Every entry the panel draws has exactly one of these states.
export const OFFERED = 'offered' // open, nothing typed or picked
export const DRAFTED = 'drafted' // open, with an answer for this revision
export const UPDATED = 'updated' // open, with a draft typed for an older revision
export const CHANGED = 'changed' // the server refused an answer to this revision
export const SENDING = 'sending' // in a submission still in flight
export const SENT = 'sent' // accepted; read-only until the turn it started ends
export const SECRET_OPEN = 'secret_open'
export const SECRET_CONSUMING = 'secret_consuming'
export const SECRET_DONE = 'secret_done' // this tab entered or cancelled it
export const RESTART_PRESSING = 'restart_pressing'
export const RESTART_REQUESTED = 'restart_requested'

// States the owner can still edit, and the shared Submit carry an answer from.
const ANSWERABLE = new Set([OFFERED, DRAFTED, UPDATED, CHANGED])
export const isEditable = state => ANSWERABLE.has(state)
// Settlements this tab made that leave once a turn after them has ended.
const LEAVES_AFTER_TURN = new Set([SENT, SECRET_DONE])

export function initialOwnerRequestsLocal(drafts = {}, files = []) {
  return { drafts, files, held: {}, changed: {}, notes: {}, unsent: {}, submitting: false, error: '', cid: null, turnActive: false }
}

// A restart's one option: picked, the shared Submit sends it as a press of
// Restart now (its own endpoint), never as an answer.
export const RESTART_OPTION = { id: 'restart', label: 'Restart now', description: 'Finish active work, then restart once.' }
export const isRestartPress = entry => entry.request.kind === 'restart' && (entry.answer?.selected || []).length > 0

// Files go with a question's or an approval's answer, never a restart's.
export const takesFiles = request => request.kind === 'question' || request.kind === 'approval'

/**
 * Whether a picked option and the owner's own reply exclude each other: on
 * an approval, a restart and a one-choice question the answer is either one
 * option or the reply (typed text and files), never both, so typed text never
 * rides along with an approval or a restart. Several choices take both.
 */
export const pickOrReply = request => request.kind === 'approval' || request.kind === 'restart'
  || (request.kind === 'question' && !request.multiple)

/**
 * Whether the entry's reply is set aside: an option is picked where a pick
 * and a reply exclude each other. The reply stays in its row, muted, and is
 * not sent; typing in it or unpicking makes it the answer again.
 */
export const replySetAside = (request, answer) => pickOrReply(request) && (answer?.selected || []).length > 0

/**
 * An option's label as the block shows it: an agent's trailing
 * "(Recommended)" becomes a tag beside the label rather than part of its
 * wording. Display only: the stored label, the answer sent and the matching
 * of answers to options keep the label as written.
 */
export function shownOptionLabel(label) {
  const text = typeof label === 'string' ? label : ''
  const bare = text.replace(/\s*\(\s*recommended\s*\)\s*$/i, '')
  return bare && bare !== text ? { label: bare, recommended: true } : { label: text, recommended: false }
}

const ownFiles = (local, request) => (takesFiles(request) ? local.files.filter(file => file.group === request.id) : [])

function filled(request, draft) {
  if (!draft) return false
  return Boolean(String(draft.text || '').trim()) || (draft.selected || []).length > 0
}

function openState(request, local) {
  if (request.kind === 'secret') {
    return request.state?.status === 'consuming' ? SECRET_CONSUMING : SECRET_OPEN
  }
  const draft = local.drafts[request.id]
  if (local.changed[request.id] === request.revision) return CHANGED
  // A file alone answers, like typed text, and like it belongs to the
  // revision it was attached to (`attach` stamps the draft).
  if (!filled(request, draft) && !ownFiles(local, request).some(file => file.status === 'done')) return OFFERED
  return draft?.revision === request.revision ? DRAFTED : UPDATED
}

/**
 * What the panel shows: `entries` in place order, each `{ id, index, request,
 * state, answer, files, note }`, and the shared Submit's `{ visible, ready,
 * count, total, label }`. `answer` and `files` are what the entry shows as
 * picked, typed and attached: the draft while open, what was sent once sent. An entry this tab settled stays where
 * it was, even after the projection drops it.
 */
export function ownerRequestsView(requests, local) {
  const open = (requests || []).filter(request => request?.id)
  const shown = new Set()
  const entries = open.map(request => {
    const held = local.held[request.id]
    // A request asked again after this tab settled it shows as asked now.
    if (held && !(request.revision > held.request.revision)) {
      shown.add(request.id)
      return { id: request.id, request: held.request, state: held.status, answer: held.answer, files: held.files || [], secretStatus: held.secretStatus }
    }
    const entry = {
      id: request.id,
      request,
      state: openState(request, local),
      answer: local.drafts[request.id] || null,
      files: ownFiles(local, request),
      note: local.notes[request.id] || '',
    }
    // A draft for an older wording shows no picks, so its reply is the answer.
    entry.replyAside = entry.state !== UPDATED && replySetAside(request, entry.answer)
    return entry
  })
  const away = Object.values(local.held)
    .filter(held => !shown.has(held.request.id) && !open.some(request => request.id === held.request.id))
    .sort((a, b) => a.index - b.index)
  for (const held of away) {
    entries.splice(Math.min(held.index, entries.length), 0, {
      id: held.request.id, request: held.request, state: held.status, answer: held.answer, files: held.files || [], secretStatus: held.secretStatus,
    })
  }
  entries.forEach((entry, index) => { entry.index = index })
  const answerable = entries.filter(entry => entry.request.kind !== 'secret' && ANSWERABLE.has(entry.state))
  const drafted = answerable.filter(entry => entry.state === DRAFTED)
  const count = drafted.length
  const total = answerable.length
  // A draft for an older wording is shown as Updated and is not sent until
  // edited; Submit says so rather than silently leaving it out.
  const updated = answerable.filter(entry => entry.state === UPDATED).length
  // As in the composer, a file still uploading holds Submit until it lands.
  const uploading = drafted.some(entry => entry.files.some(file => file.status === 'uploading'))
  let label = count > 0 && count < total ? `Submit ${count} of ${total} answers` : 'Submit'
  if (count === 0 && updated > 0) label = updated === 1 ? 'Edit the updated answer to send it' : 'Edit the updated answers to send them'
  if (local.submitting) label = 'Submitting…'
  else if (total === 0) label = 'Submitted'
  return {
    entries,
    submit: {
      visible: total > 0 || entries.some(entry => entry.state === SENDING || entry.state === SENT),
      ready: count > 0 && !local.submitting && !uploading,
      count,
      total,
      label,
    },
  }
}

/** What an entry sends: its draft without a reply set aside, and the files
 * of its reply when that reply is the answer. */
export function sentPart(entry) {
  if (!entry.replyAside) return { answer: entry.answer, files: entry.files }
  return { answer: { ...entry.answer, text: '' }, files: [] }
}

/** The reply an entry set aside: its typed text and its uploaded files, which
 * the panel moves to the message box once the pick was sent, so nothing typed
 * is lost. Null when nothing is set aside. */
export function asideReply(entry) {
  if (!entry.replyAside) return null
  const text = String(entry.answer?.text || '').trim()
  const files = (entry.files || []).filter(file => file.status === 'done')
  return text || files.length ? { text, files } : null
}

/** The answers endpoint's items for the entries a submission carries (a
 * restart's press is not one). */
export function answerItems(entries) {
  return entries.map(entry => {
    const { request } = entry
    const { answer } = sentPart(entry)
    const text = String(answer?.text || '')
    const selected = request.kind === 'restart' ? [] : (answer?.selected || [])
    return {
      request_id: request.id,
      revision: request.revision,
      ...(selected.length ? { selected } : {}),
      ...(text.trim() ? { text } : {}),
    }
  })
}

/** The answers endpoint's `attachments`: each uploaded file of the entries a
 * submission carries, tagged with the request it answers. */
export function answerAttachments(entries) {
  return entries.map(entry => ({ request: entry.request, files: sentPart(entry).files })).flatMap(({ request, files }) => files
    .filter(file => file.status === 'done')
    .map(({ name, size, mime_type }) => ({ name, size, mime_type, request_id: request.id })))
}

function edited(state, request, change) {
  const prior = state.drafts[request.id]
  const base = prior?.revision === request.revision ? prior : { selected: [], text: prior?.text || '' }
  const draft = { ...base, ...change(base), revision: request.revision }
  const { [request.id]: _refused, ...changed } = state.changed
  return { ...state, drafts: { ...state.drafts, [request.id]: draft }, changed, error: '', cid: null }
}

function withHeld(state, id, update) {
  const held = state.held[id]
  if (!held) return state
  return { ...state, held: { ...state.held, [id]: { ...held, ...update } } }
}

function withoutHeld(state, ids) {
  const held = { ...state.held }
  for (const id of ids) delete held[id]
  return held
}

const sendingIds = state => Object.values(state.held)
  .filter(held => held.status === SENDING).map(held => held.request.id)

/** Owner actions and network outcomes. Every transition is here. */
export function ownerRequestsReducer(state, action) {
  switch (action.type) {
    case 'pick': {
      const { request, optionId } = action
      return edited(state, request, draft => {
        const on = draft.selected.includes(optionId)
        // Where a pick and a reply exclude each other, a pick sets the reply
        // aside (replySetAside) without clearing it.
        if (pickOrReply(request)) return { selected: on ? [] : [optionId] }
        return { selected: on ? draft.selected.filter(id => id !== optionId) : [...draft.selected, optionId] }
      })
    }
    case 'type':
      // Typing a reply makes it the answer: it clears an excluding pick.
      return edited(state, action.request, () => ({
        text: action.text, ...(pickOrReply(action.request) && action.text.trim() ? { selected: [] } : {}),
      }))
    case 'attach':
      // A file is part of the reply, so attaching one does too.
      return edited(state, action.request, () => (pickOrReply(action.request) ? { selected: [] } : {}))
    case 'closed': {
      // Requests that left the open list (not merely hidden): their drafts go.
      const drafts = { ...state.drafts }
      for (const id of action.ids) delete drafts[id]
      return { ...state, drafts }
    }
    case 'files':
      // The upload chips as they are now; a changed set is a new submission.
      return { ...state, files: action.files, error: '', cid: state.submitting ? state.cid : null }
    case 'submit': {
      const held = { ...state.held }
      for (const entry of action.entries) {
        // Shown as sent: what was sent, never a reply set aside.
        const sent = sentPart(entry)
        held[entry.id] = {
          request: entry.request, index: entry.index, status: SENDING, answer: sent.answer,
          files: sent.files.filter(file => file.status === 'done'), turnSeen: state.turnActive, cid: action.cid,
        }
      }
      return { ...state, held, submitting: true, error: '', cid: action.cid }
    }
    case 'submit_ok': {
      const ids = sendingIds(state)
      const held = { ...state.held }
      const drafts = { ...state.drafts }
      for (const id of ids) {
        // A turn that ended while it was in flight already took it.
        if (held[id].turnEnded) delete held[id]
        else held[id] = { ...held[id], status: SENT }
        delete drafts[id]
      }
      return { ...state, held, drafts, submitting: false, cid: null }
    }
    case 'submit_refused': {
      const ids = sendingIds(state)
      const changed = { ...state.changed }
      if (action.code === 'request_changed') {
        const named = action.requestIds?.length ? action.requestIds : ids
        for (const id of named) {
          const request = state.held[id]?.request
          if (request) changed[id] = request.revision
        }
      }
      // A refusal is final for these answers; a lost response may be retried
      // with the same cid, which the server answers without a second write.
      // Such answers most likely landed: while their drafts are unchanged,
      // their requests closing is no reason to move them to the message box.
      const lost = action.code === 'failed' || action.code === 'offline'
      const unsent = lost ? Object.fromEntries(ids.map(id => [id, state.drafts[id]]).filter(([, draft]) => draft)) : {}
      return { ...state, held: withoutHeld(state, ids), changed, unsent, submitting: false, error: action.code, cid: lost ? state.cid : null }
    }
    case 'press': {
      const { [action.entry.id]: _note, ...notes } = state.notes
      return {
        ...state,
        notes,
        held: { ...state.held, [action.entry.id]: { request: action.entry.request, index: action.entry.index, status: RESTART_PRESSING, answer: sentPart(action.entry).answer, turnSeen: state.turnActive } },
      }
    }
    case 'press_ok': {
      const { [action.id]: _sent, ...drafts } = state.drafts
      return { ...withHeld(state, action.id, { status: RESTART_REQUESTED }), drafts }
    }
    case 'recorded': {
      // A press the conversation now shows in an answer's record, as it
      // stands (requested, or restarted), leaves the block: never drawn twice,
      // and never left reading as pending after its restart.
      const ids = action.ids.filter(id => state.held[id]?.status === RESTART_REQUESTED)
      return ids.length ? { ...state, held: withoutHeld(state, ids) } : state
    }
    case 'press_failed':
      // The chat was read once after the failure: either the press was
      // recorded, or the entry is shown again with what that read said.
      if (action.outcome === 'recorded') return ownerRequestsReducer(state, { type: 'press_ok', id: action.id })
      return { ...state, held: withoutHeld(state, [action.id]), notes: { ...state.notes, [action.id]: action.outcome } }
    case 'secret_done':
      return {
        ...state,
        held: { ...state.held, [action.entry.id]: { request: action.entry.request, index: action.entry.index, status: SECRET_DONE, secretStatus: action.status, turnSeen: state.turnActive } },
      }
    case 'turn': {
      // An entry sent while a turn already runs leaves when that turn ends.
      const held = {}
      for (const [id, entry] of Object.entries(state.held)) {
        if (action.active) held[id] = { ...entry, turnSeen: true }
        else if (entry.turnSeen && entry.status === SENDING) held[id] = { ...entry, turnEnded: true }
        else if (!(entry.turnSeen && LEAVES_AFTER_TURN.has(entry.status))) held[id] = entry
      }
      return { ...state, held, turnActive: Boolean(action.active) }
    }
    default:
      return state
  }
}

/** The submissions (their cids) whose entries this tab still shows as sent
 * or sending, in place: their records stay out of the transcript meanwhile. */
export function heldAnswerCids(local) {
  return [...new Set(Object.values(local.held)
    .filter(held => (held.status === SENDING || held.status === SENT) && held.cid)
    .map(held => held.cid))].sort()
}

/**
 * What the owner typed or attached for requests that closed without their
 * submit here (`ids`): the typed text, oldest entry first, and the uploaded
 * files, to move into the chat's message box. Only entries with something
 * typed or attached are named in `ids` of the result.
 */
export function rescuedDrafts(ids, drafts, files) {
  const rescued = []
  const texts = []
  const moved = []
  const waiting = []
  for (const id of ids) {
    const text = String(drafts[id]?.text || '').trim()
    const own = (files || []).filter(file => file.group === id && (file.status === 'done' || file.status === 'uploading'))
    if (!text && !own.length) continue
    rescued.push(id)
    if (text) texts.push(text)
    for (const file of own) (file.status === 'done' ? moved : waiting).push(file)
  }
  return { ids: rescued, text: texts.join('\n\n'), files: moved, waiting }
}

/** The open requests with the ones that left the list but are still shown
 * while their closing is confirmed (`lingering`: id -> { request, index }),
 * each at its place. */
export function withLingering(requests, lingering) {
  const list = (requests || []).filter(request => request?.id)
  if (!lingering?.size) return list
  const open = new Set(list.map(request => request.id))
  const shown = [...list]
  for (const { request, index } of [...lingering.values()].sort((a, b) => a.index - b.index)) {
    if (!open.has(request.id)) shown.splice(Math.min(index, shown.length), 0, request)
  }
  return shown
}

function plainOptions(options) {
  return (Array.isArray(options) ? options : [])
    .filter(option => option && typeof option === 'object' && typeof option.label === 'string')
    .map((option, index) => ({
      id: typeof option.id === 'string' ? option.id : String(index),
      label: option.label,
      ...(typeof option.description === 'string' && option.description ? { description: option.description } : {}),
    }))
}

/**
 * An answer continuation's record as its block shows it: `entries` (each an
 * answered request, its `answer` and `files`, in the block's entry shape) and
 * the requests of the block not answered there. A record saved before answers
 * kept their request (no `asked`) shows what it can: its picks as the chosen
 * options, its typed text.
 */
export function answeredBlockView(answers, unanswered = [], attachments = []) {
  const items = (Array.isArray(answers) ? answers : []).filter(item => item && typeof item === 'object')
  const entries = items.map((item, index) => {
    const asked = item.asked && typeof item.asked === 'object' ? item.asked : null
    const labels = Array.isArray(item.selected) ? item.selected.filter(label => typeof label === 'string') : []
    const options = asked ? plainOptions(asked.options) : labels.map((label, i) => ({ id: String(i), label }))
    const chosen = asked
      ? (Array.isArray(item.chosen) ? item.chosen : options.filter(option => labels.includes(option.label)).map(option => option.id))
      : options.map(option => option.id)
    const kind = typeof item.kind === 'string' ? item.kind : asked?.kind || 'question'
    const request = {
      id: String(asked?.id || item.key || `answer-${index}`),
      kind,
      prompt: String(asked?.prompt || item.prompt || ''),
      ...(asked?.context ? { context: String(asked.context) } : {}),
      options,
      ...(asked?.multiple ? { multiple: true } : {}),
    }
    const names = Array.isArray(item.files) ? item.files : []
    // A Restart now press: its one option picked, and what it has come to.
    const pressed = kind === 'restart' && typeof item.restart === 'string'
    return {
      id: request.id,
      index,
      request,
      state: SENT,
      ...(pressed ? { restartStatus: item.restart } : {}),
      answer: { selected: pressed ? [RESTART_OPTION.id] : chosen, text: typeof item.text === 'string' ? item.text : '' },
      // A file names the request it answers; older records only its name.
      files: (Array.isArray(attachments) ? attachments : []).filter(file => names.includes(file?.name)
        && (!file.request_id || !asked?.id || file.request_id === asked.id)),
    }
  })
  const answered = new Set(entries.map(entry => entry.id))
  const rest = (Array.isArray(unanswered) ? unanswered : [])
    .filter(item => item && typeof item === 'object' && !answered.has(item.id))
    .map((item, index) => ({
      id: String(item.id || `asked-${index}`),
      kind: typeof item.kind === 'string' ? item.kind : 'question',
      prompt: String(item.prompt || ''),
      context: typeof item.context === 'string' ? item.context : '',
      options: plainOptions(item.options),
    }))
  return { entries, unanswered: rest, byParticipant: items.some(item => item.by === 'participant') }
}

/** Whether a transcript row is an answer's record (a hidden continuation
 * carrying `owner_answers`). */
export const isAnswerRecord = msg => Boolean(msg?.hidden) && Array.isArray(msg.owner_answers) && msg.owner_answers.length > 0

/** The restart requests whose Restart now press the answer records `records`
 * show (the server places a press in the record of the block it was made
 * from, or on the continuation reporting its restart). */
export function recordedRestartIds(records) {
  const ids = new Set()
  for (const msg of records || []) {
    if (!isAnswerRecord(msg)) continue
    for (const item of msg.owner_answers) {
      if (item?.kind === 'restart' && typeof item.restart === 'string' && item.asked?.id) ids.add(String(item.asked.id))
    }
  }
  return [...ids].sort()
}

/** The row a turn's block follows when that turn's first reply row is
 * `first`: the row before the messages that started it (the owner's words,
 * an answer's record, a continuation), then past the records of answers
 * given there. -1 is before every row. */
function beforeTurn(messages, first) {
  let after = first - 1
  while (after >= 0 && messages[after]?.role === 'user') after -= 1
  return pastRecords(messages, after)
}

function pastRecords(messages, after) {
  while (after + 1 < messages.length && isAnswerRecord(messages[after + 1])) after += 1
  return after
}

// What an owner_input call did, from its saved result; a call whose result
// is not readable counts by its op unless it failed.
const ASKED_RESULT = /\\?"result\\?"\s*:\s*\\?"(\w+)/

/** Whether the saved reply `msg` asked the owner something: one of its
 * owner_input calls added a request or reworded one (a new revision). */
export function asksOwner(msg, openKeys = null) {
  if (msg?.role !== 'assistant' || !Array.isArray(msg.blocks)) return false
  return msg.blocks.some(block => {
    if (block?.type !== 'tool') return false
    const asked = ownerInputAsked(typeof block.input === 'string' || block.input == null ? block
      : { ...block, input: JSON.stringify(block.input) })
    if (!asked || (asked.op !== 'add' && asked.op !== 'update')) return false
    if (openKeys && !openKeys.has(asked.key)) return false
    const output = typeof block.output === 'string' ? block.output : JSON.stringify(block.output ?? '')
    const result = output.match(ASKED_RESULT)?.[1]
    if (result) return result === 'created' || result === 'revised'
    return block.status !== 'running' && !toolBlockFailed(block)
  })
}

/** Last saved reply that added or revised an open request. With its ask row
 * outside the loaded window, retain the end fallback. */
export function ownerBlockHome(messages, { upTo = messages.length - 1, rootOf = () => null, asks = asksOwner, askingRuns = null }) {
  for (let i = upTo; i >= 0; i -= 1) if (askingRuns ? askingRuns.has(rootOf(messages[i])) : asks(messages[i])) {
    const root = rootOf(messages[i])
    if (!root) return i
    for (let end = upTo; end > i; end -= 1) if (rootOf(messages[end]) === root) return end
    return i
  }
  return upTo
}

/** A saved ask fixes the block's place, independently of focus and this tab's
 * render history. During a run, exclude that run's rows until it completes so
 * a new ask changes content and place in the same commit. */
export function ownerBlockPlace({ messages, turnStarting, runningRoot = null, rootOf = () => null, asks = asksOwner, askingRuns = null }) {
  const home = upTo => ownerBlockHome(messages, { upTo, rootOf, asks, askingRuns })
  if (!turnStarting) return { after: messages.length ? home(messages.length - 1) : null }
  const first = runningRoot ? messages.findIndex(msg => rootOf(msg) === runningRoot) : -1
  // A fresh tab may know a run is starting before it knows its first row.
  // The ask anchor does not need to guess which earlier owner row started it.
  const upTo = first >= 0 ? beforeTurn(messages, first) : messages.length - 1
  return { after: messages.length ? pastRecords(messages, home(upTo)) : null }
}

/**
 * The requests the block draws, of the chat's open `requests`. While a run is
 * in progress in this view, `began` holds those open when it began (by id),
 * and the block draws only those, as they were then: it holds the place it
 * had then (ownerBlockPlace), so a request opened or reworded since, which a
 * turn's end shows, waits until that run is over here and is drawn where it
 * belongs, at the end of the reply that asked it, in one change, not first
 * where the block was. One closed since leaves at once. `began` is null when
 * no run is in progress: every request is drawn as it is.
 */
export function ownerRequestsDrawn(requests, began) {
  if (!began) return requests
  const drawn = []
  for (const request of requests) {
    const was = began.get(String(request?.id))
    if (was) drawn.push(was.revision === request.revision ? request : was)
  }
  return drawn.length === requests.length && drawn.every((request, i) => request === requests[i]) ? requests : drawn
}

/**
 * Whether the block steps aside, at its place, into one folded line: as the
 * request-list card did once the owner carried the conversation on below it
 * instead of answering. A message of the owner's is queued or steering in
 * this view (`ownerQueued`), or a turn is starting or running
 * (`turnStarting`) and one of their messages follows the block's place
 * (`after`, as ownerBlockPlace gives it without stepping aside). A turn the
 * owner did not start (a wait, a helper's result, a scheduled run) or that
 * their answer on the block started writes below it, live. So does the owner
 * being in it (`engaged`: focus inside or a press held), whatever started the
 * turn, so nothing vanishes under their finger. Display only: no request is
 * settled.
 */
export function ownerBlockAside({ messages, after, turnStarting, ownerQueued = false, isOwnerMessage, engaged = false }) {
  if (engaged) return false
  if (ownerQueued) return true
  if (!turnStarting || after == null) return false
  for (let i = after + 1; i < messages.length; i += 1) if (isOwnerMessage(messages[i])) return true
  return false
}

/** A pending (queued or steering) row that is the owner's own message and
 * still on its way to a turn: not a hidden carrier, an app's or a guest's
 * row, a failed send kept only for recovery, or a row a Stop holds. */
export const isOwnerPendingMessage = msg => Boolean(msg) && !msg.hidden && !msg.recoveryAvailable && !msg.held
  && msg.kind !== 'continuation' && msg.kind !== 'auto_continuation' && msg.kind !== 'side_question'
  && msg._initiated_by_app_id == null && msg._browser_grant_id == null

/** A request as the stepped-aside line lists it (what it asked, read-only). */
export function askedItem(request) {
  const secure = request?.kind === 'secret' ? request.secure_input || {} : null
  return {
    id: String(request?.id || ''),
    kind: typeof request?.kind === 'string' ? request.kind : 'question',
    prompt: String((secure && secure.title) || request?.prompt || ''),
    context: String((secure && secure.description) || request?.context || ''),
    options: plainOptions(request?.options),
  }
}

/** What a stepped-aside line lists: everything it listed before (`asked`),
 * each request updated to its latest wording, and the requests open now. */
export function withAsked(asked, requests) {
  const byId = new Map((asked || []).map(item => [item.id, item]))
  for (const request of requests || []) if (request?.id) byId.set(String(request.id), askedItem(request))
  return [...byId.values()]
}

/** The rows with each stepped-aside line (`traces`: `{ after, node }`, `after`
 * as in withOwnerBlock, -1 before every row) after its row, before any block
 * placed after the same row. */
export function withTraces(rows, traces) {
  if (!traces?.length) return rows
  const placed = [...rows]
  for (const { after, node } of traces) {
    if (after == null || after >= placed.length) continue
    if (after < 0) placed[0] = [node, ...(placed[0] || [])]
    else placed[after] = [...placed[after], node]
  }
  return placed
}

/**
 * Where each answer record is drawn (index of the row it follows), for the
 * An answer record carries the asking run of its block. Its saved position
 * is the fallback for older records or when that reply is outside this page.
 */
export function recordPlaces(messages, { rootOf }) {
  const places = new Map()
  messages.forEach((msg, i) => {
    if (!isAnswerRecord(msg)) return
    const askedRun = typeof msg.owner_block_run_id === 'string' ? msg.owner_block_run_id : null
    if (askedRun) {
      let target = -1
      for (let j = 0; j < i; j += 1) if (rootOf(messages[j]) === askedRun) target = j
      if (target >= 0 && target < i - 1) {
        places.set(i, places.get(target) ?? target)
        return
      }
    }
    const run = isAnswerRecord(msg) && typeof msg.answered_during_run === 'string' ? msg.answered_during_run : null
    if (!run) return
    const first = messages.findIndex(other => rootOf(other) === run)
    if (first < 0 || first > i) return
    const target = beforeTurn(messages, first)
    if (target < i - 1) places.set(i, places.get(target) ?? target)
  })
  return places
}

/** The transcript's rows (one array per message) with each answer record
 * moved to its place (recordPlaces). */
export function withRecordsInPlace(messages, rows, placing) {
  const places = recordPlaces(messages, placing)
  if (!places.size) return rows
  const placed = [...rows]
  for (const [i, target] of places) {
    placed[target < 0 ? 0 : target] = target < 0 ? [...rows[i], ...placed[0]] : [...placed[target], ...rows[i]]
    placed[i] = []
  }
  return placed
}

/**
 * The reply a row placed after row `after` belongs to: the reply group
 * (`replyGroups`, by row index) ending at `after`, or followed by hidden rows
 * only up to it. What the chat places there (the block of open requests, an
 * answered block, the line one left) is part of that message, above its
 * footer. `tail` is the last of the hidden rows after the group, where its
 * footer then goes. Null when `after` follows an owner's or another visible
 * row.
 */
export function replyHostAt(messages, after, replyGroups) {
  if (after == null || after < 0) return null
  let at = after
  while (at >= 0 && !replyGroups.has(at) && messages[at]?.hidden) at -= 1
  const group = at >= 0 ? replyGroups.get(at) : undefined
  if (!group || group.end !== at) return null
  let tail = group.end
  while (tail + 1 < messages.length && messages[tail + 1]?.hidden && !replyGroups.has(tail + 1)) tail += 1
  return { group, tail }
}

/** The transcript's rows (one array per message) with the block after row
 * `after`, flattened, and each footer (`footers`: row index -> node) after
 * everything placed after its row, the block included; the block is added at
 * the end by the caller when `after` is null. */
export function withOwnerBlock(rows, after, block, footers = null) {
  if (!footers?.size) return (after == null ? rows : [...rows.slice(0, after + 1), [block], ...rows.slice(after + 1)]).flat()
  return [...(after != null && after < 0 ? [block] : []),
    ...rows.flatMap((row, i) => [...row, ...(i === after ? [block] : []), ...(footers.has(i) ? [footers.get(i)] : [])])]
}

/** The `owner_requests` of a chat detail, runtime or cache value. */
export function ownerRequestsOf(data) {
  return Array.isArray(data?.owner_requests) ? data.owner_requests : []
}

/**
 * What a failed Restart now press amounts to, from the requests read once
 * after it: recorded (the request left the list), offered again at the same
 * revision (or refused as unavailable), or gone (changed since it was shown).
 */
export function restartPressOutcome(requests, request, error) {
  if (Number(error?.status) === 403) return 'forbidden'
  const now = (requests || []).find(entry => entry?.id === request.id)
  if (!now) return 'recorded'
  if (now.revision !== request.revision) return 'gone'
  return (error?.code || error?.detail?.code) === 'restart_unavailable' ? 'unavailable' : 'offered'
}
