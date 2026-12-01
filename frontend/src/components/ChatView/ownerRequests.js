/* The owner-requests panel's model: one pure view of the chat's open requests and one reducer for what the owner does and what the network answers. */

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
  return { drafts, files, held: {}, changed: {}, notes: {}, submitting: false, error: '', cid: null, turnActive: false }
}

// A restart's one option: picked, the shared Submit sends it as a press of
// Restart now (its own endpoint), never as an answer.
export const RESTART_OPTION = { id: 'restart', label: 'Restart now', description: 'Finish active work, then restart once.' }
export const isRestartPress = entry => entry.request.kind === 'restart' && (entry.answer?.selected || []).length > 0

// Files go with a question's or an approval's answer, never a restart's.
export const takesFiles = request => request.kind === 'question' || request.kind === 'approval'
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
    return {
      id: request.id,
      request,
      state: openState(request, local),
      answer: local.drafts[request.id] || null,
      files: ownFiles(local, request),
      note: local.notes[request.id] || '',
    }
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

/** The answers endpoint's items for the entries a submission carries (a
 * restart's press is not one). */
export function answerItems(entries) {
  return entries.map(({ request, answer }) => {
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
  return entries.flatMap(({ request, files }) => files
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
        // Restart now or a reply instead: picking it clears the reply.
        if (request.kind === 'restart') return { selected: on ? [] : [optionId], text: '' }
        if (request.kind === 'question' && request.multiple) {
          return { selected: on ? draft.selected.filter(id => id !== optionId) : [...draft.selected, optionId] }
        }
        return { selected: on ? [] : [optionId] }
      })
    }
    case 'type':
      return edited(state, action.request, () => ({
        text: action.text, ...(action.request.kind === 'restart' ? { selected: [] } : {}),
      }))
    case 'attach':
      return edited(state, action.request, () => ({}))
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
        held[entry.id] = {
          request: entry.request, index: entry.index, status: SENDING, answer: entry.answer,
          files: entry.files.filter(file => file.status === 'done'), turnSeen: state.turnActive, cid: action.cid,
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
      const cid = action.code === 'failed' || action.code === 'offline' ? state.cid : null
      return { ...state, held: withoutHeld(state, ids), changed, submitting: false, error: action.code, cid }
    }
    case 'press': {
      const { [action.entry.id]: _note, ...notes } = state.notes
      return {
        ...state,
        notes,
        held: { ...state.held, [action.entry.id]: { request: action.entry.request, index: action.entry.index, status: RESTART_PRESSING, answer: action.entry.answer, turnSeen: state.turnActive } },
      }
    }
    case 'press_ok': {
      const { [action.id]: _sent, ...drafts } = state.drafts
      return { ...withHeld(state, action.id, { status: RESTART_REQUESTED }), drafts }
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
  for (const id of ids) {
    const text = String(drafts[id]?.text || '').trim()
    const own = (files || []).filter(file => file.group === id && file.status === 'done')
    if (!text && !own.length) continue
    rescued.push(id)
    if (text) texts.push(text)
    moved.push(...own)
  }
  return { ids: rescued, text: texts.join('\n\n'), files: moved }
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
    return {
      id: request.id,
      index,
      request,
      state: SENT,
      answer: { selected: chosen, text: typeof item.text === 'string' ? item.text : '' },
      files: (Array.isArray(attachments) ? attachments : []).filter(file => names.includes(file?.name)),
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

/**
 * Where the block of open requests sits in the conversation `messages`.
 * At rest (no turn starting or running, and the owner not in the block:
 * focus inside it or a press on it) it is the end, `{ moves: true, after:
 * null }`, and the caller remembers the key of the last row as `rest`. Once
 * a turn starts it stays after that row, and after the records of answers
 * given right there, so the turn writes below it; when the turn ends it
 * moves to the new end, but not while the owner is in it. `rest` is
 * `undefined` when the chat was opened mid-turn: the block then sits before
 * the message that started the turn (`isTurnStart`). `after` is the index
 * of the row the block follows (-1: before every row), or null for the end.
 */
export function ownerBlockPlace({ messages, keyOf, rest, turnStarting, engaged, isTurnStart }) {
  if (!turnStarting && !engaged) return { moves: true, after: null }
  let after = null
  if (rest !== undefined) {
    after = rest === null ? -1 : messages.findIndex((msg, i) => keyOf(msg, i) === rest)
    if (rest !== null && after < 0) after = null
  } else if (turnStarting) {
    const start = messages.findLastIndex(msg => isTurnStart(msg))
    after = start >= 0 ? start - 1 : null
  }
  if (after != null) {
    while (after + 1 < messages.length && isAnswerRecord(messages[after + 1])) after += 1
  }
  return { moves: false, after }
}

/** The transcript's rows (one array per message) with the block after row
 * `after`, flattened; the block is added at the end by the caller when
 * `after` is null. */
export function withOwnerBlock(rows, after, block) {
  return (after == null ? rows : [...rows.slice(0, after + 1), [block], ...rows.slice(after + 1)]).flat()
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
