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
export const SENT = 'sent' // an answer's record (AnsweredBlock); the block never holds one
export const SECRET_OPEN = 'secret_open'
export const SECRET_CONSUMING = 'secret_consuming'
export const SECRET_DONE = 'secret_done' // this tab entered or cancelled it, until its record shows it
export const RESTART_PRESSING = 'restart_pressing'
export const RESTART_REQUESTED = 'restart_requested'

// States the owner can still edit, and the shared Submit carry an answer from.
const ANSWERABLE = new Set([OFFERED, DRAFTED, UPDATED, CHANGED])
// What the owner has sent from this block and it still draws: answers on
// their way, or a Restart now press. Both keep the block's foot and grey.
const WENT = new Set([SENDING, RESTART_PRESSING, RESTART_REQUESTED])
export const wentFromBlock = entry => WENT.has(entry.state)
export const isEditable = state => ANSWERABLE.has(state)
// What this tab drew until the transcript's record of it arrives: a
// settlement, or answers whose record a read brought before their response
// (the server publishes the commit before the 202), with a press they carried.
const LEAVES_WHEN_RECORDED = new Set([SENDING, RESTART_PRESSING, RESTART_REQUESTED, SECRET_DONE])
// On its way: its record stands for it even on a list that has not caught up.
const ON_ITS_WAY = new Set([SENDING, RESTART_PRESSING])
const PRESSED = new Set([RESTART_PRESSING, RESTART_REQUESTED])

export function initialOwnerRequestsLocal(drafts = {}, files = []) {
  return { drafts, files, held: {}, changed: {}, notes: {}, submitting: false, error: '', cid: null, cidFor: {} }
}

// A restart's one option: picked, the shared Submit sends it as a press of
// Restart now (its own endpoint), never as an answer.
export const RESTART_OPTION = { id: 'restart', label: 'Restart now', description: 'Finish active work, then restart once.' }
export const isRestartPress = entry => entry.request.kind === 'restart' && (entry.answer?.selected || []).length > 0

// Files go with a question's or an approval's answer, never a restart's.
export const takesFiles = request => request.kind === 'question' || request.kind === 'approval'

/**
 * Whether a picked option and the owner's own reply exclude each other: on
 * an approval, a restart, an edit mode request and a one-choice question the answer is either one
 * option or the reply (typed text and files), never both, so typed text never
 * rides along with an approval or a restart. Several choices take both.
 */
export const pickOrReply = request => ['approval', 'restart', 'edit_mode'].includes(request.kind)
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

// How an approval's options say no, as every agent is told to offer it.
const DECLINES = /^not now\b/i

/**
 * The option a tick on the approvals checklist chooses: the other of exactly
 * two options, one of which is "Not now". The platform cannot otherwise tell
 * which of an agent's options means yes, so any other shape (three choices, a
 * decline in other words) is null and keeps its own full entry.
 */
export function approvingOption(request) {
  const options = request?.kind === 'approval' ? request.options || [] : []
  const yes = options.filter(option => !DECLINES.test(String(option.label || '').trim()))
  return options.length === 2 && yes.length === 1 ? yes[0] : null
}

/**
 * A request's prompt with each pull request it names in full (owner/repo#12,
 * which the platform links) as that link, and the links left to list below it.
 * A prompt with code or links of its own is left as written.
 */
export function linkedPrompt({ prompt = '', links = [] }) {
  if (/[`[]/.test(prompt)) return { prompt, links }
  let text = prompt
  const left = links.filter(({ url }) => {
    const [, repo, number] = /^https:\/\/github\.com\/([\w.-]+\/[\w.-]+)\/pull\/(\d+)$/.exec(url) || []
    if (!repo) return true
    const before = text
    text = text.replace(new RegExp(`(^|[^\\w./-])(${repo.replaceAll('.', '\\.')}#${number})(?!\\d)`, 'i'), (_, lead, name) => `${lead}[${name}](${url})`)
    return text === before
  })
  return { prompt: text, links: left }
}

/** The entries drawn together as the approvals checklist: every approval a
 * tick can answer, once there are at least two. One alone is an ordinary
 * entry. */
export function approvalChecklist(entries) {
  const list = entries.filter(entry => approvingOption(entry.request) && !isSetCard(entry.request))
  return list.length > 1 ? list : []
}

/** What the entry's picks stand for now: none that were made for an older
 * wording or that the server refused. */
const standingPicks = entry => (entry.state === UPDATED || entry.state === CHANGED ? [] : entry.answer?.selected || [])

/** Whether a request is a set card (PullSetCard): its own rows and buttons,
 * never in the checklist or the shared Submit. */
export const isSetCard = request => Boolean(request?.pull_set)

/** Whether the entry's answer, as it would be sent now, is its approval. */
export const isApproved = entry => standingPicks(entry).includes(approvingOption(entry.request)?.id)

/** Whether Select all ticks the entry: open and not answered yet. A pick (one
 * made for an older wording too, which may have meant no) or a reply the owner
 * already gave is theirs to change. */
export const canTick = entry => isEditable(entry.state) && !entry.answer?.selected?.length && !hasReply(entry)

const hasReply = entry => Boolean(String(entry.answer?.text || '').trim()) || Boolean(entry.files?.length)

/** What a checklist row says beside its prompt when it is not simply ticked
 * or not: reworded since the owner answered, declined, or replied to. */
export function checklistNote(entry) {
  if (entry.state === UPDATED || entry.state === CHANGED) return 'Updated'
  if (standingPicks(entry).length) return isApproved(entry) ? '' : 'Not now'
  return hasReply(entry) ? 'Replied' : ''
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
 * picked, typed and attached: the draft while open, what is being sent while
 * it is sent. An answer on its way stays drawn while the chat still lists it
 * as sending (`sending`, request ids), even after a list that no longer has
 * it (the server publishes that list before the answer's response); the
 * commit that clears it draws its record where it was (AnsweredBlock). A
 * Restart now press or a secure input this tab settled stays where it was,
 * even after the projection drops it, until a record in the transcript shows
 * it (`recorded`, recordedSettlements: settled requests by id, and an answer
 * on its way by its own Submit's cid, since an earlier answer may have left
 * the same request open).
 */
export function ownerRequestsView(requests, local, recorded = EMPTY, sending = EMPTY) {
  const open = (requests || []).filter(request => request?.id)
  // A press on its way is recorded only by the Submit it went out with.
  const isRecorded = held => recorded.has(held.status === SENDING ? held.cid : held.request.id)
    && (held.status !== RESTART_PRESSING || Boolean(held.cid))
  const holds = held => Boolean(held) && !(LEAVES_WHEN_RECORDED.has(held.status) && isRecorded(held))
  const recordedSend = id => ON_ITS_WAY.has(local.held[id]?.status) && isRecorded(local.held[id])
  const shown = new Set()
  const entries = open.filter(request => !recordedSend(request.id)).map(request => {
    const held = local.held[request.id]
    // A request asked again after this tab settled it shows as asked now.
    if (holds(held) && !(request.revision > held.request.revision)) {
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
  // An answer on its way is drawn in its place until its record stands for
  // it: while the chat lists it as sending, whatever the list says.
  const away = Object.values(local.held)
    .filter(held => holds(held) && (held.status !== SENDING || sending.has(held.request.id))
      && !shown.has(held.request.id) && !open.some(request => request.id === held.request.id))
    .sort((a, b) => a.index - b.index)
  for (const held of away) {
    entries.splice(Math.min(held.index, entries.length), 0, {
      id: held.request.id, request: held.request, state: held.status, answer: held.answer, files: held.files || [], secretStatus: held.secretStatus,
    })
  }
  // The checklist's approvals stand together, where the first of them was asked.
  const checklist = approvalChecklist(entries)
  if (checklist.length) {
    const at = entries.indexOf(checklist[0])
    const rest = entries.filter(entry => !checklist.includes(entry))
    entries.splice(0, entries.length, ...rest.slice(0, at), ...checklist, ...rest.slice(at))
  }
  entries.forEach((entry, index) => { entry.index = index })
  const answerable = entries.filter(entry => entry.request.kind !== 'secret' && !isSetCard(entry.request)
    && ANSWERABLE.has(entry.state))
  const drafted = answerable.filter(entry => entry.state === DRAFTED)
  const count = drafted.length
  const total = answerable.length
  // A draft for an older wording is shown as Updated and is not sent until
  // edited; Submit says so rather than silently leaving it out.
  const updated = answerable.filter(entry => entry.state === UPDATED).length
  // As in the composer, a file still uploading holds Submit until it lands.
  const uploading = drafted.some(entry => entry.files.some(file => file.status === 'uploading'))
  let label = count > 0 && count < total ? `Submit ${count} of ${total} answers` : 'Submit'
  // Only approvals ticked: the button says what it grants.
  const tickable = checklist.filter(entry => isEditable(entry.state))
  if (count > 0 && tickable.length > 1 && drafted.every(isApproved)) {
    label = count === tickable.length ? `Approve all ${count}` : `Approve ${count} of ${tickable.length}`
  }
  if (count === 0 && updated > 0) label = updated === 1 ? 'Edit the updated answer to send it' : 'Edit the updated answers to send them'
  if (local.submitting) label = 'Submitting…'
  else if (total === 0) label = 'Submitted'
  return {
    entries,
    submit: {
      visible: total > 0 || entries.some(wentFromBlock),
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
      // A set card's Approve names the pull requests left ticked.
      ...(isSetCard(request) && selected.length && Array.isArray(answer?.rows) ? { rows: answer.rows } : {}),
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
  const { sent: _sent, ...kept } = prior?.revision === request.revision ? prior : { selected: [], text: prior?.text || '' }
  // An edit is a new answer: what was sent before no longer stands for it.
  const draft = { ...kept, ...change(kept), revision: request.revision }
  const { [request.id]: _refused, ...changed } = state.changed
  return { ...state, drafts: { ...state.drafts, [request.id]: draft }, changed, error: '', cid: null }
}

// The answers a Submit of `entries` carries, as what its cid stands for:
// request id -> the item sent. A typed or picked change drops the cid itself
// (`edited`), but a set card's Approve and Not now never pass through its draft.
const cidCovers = entries => Object.fromEntries(answerItems(entries.filter(entry => !isRestartPress(entry)))
  .map(item => [item.request_id, JSON.stringify(item)]))

/** The cid kept from a Submit that got no verdict, when `entries` are all
 * answers it carried; else null, and they need a cid of their own. The server
 * takes a cid it knows for a repeat and never looks at the answers, and the
 * record is shared: what an app's sheet sent is not what the block sends next. */
export function retriedCid(state, entries) {
  const covered = Object.entries(cidCovers(entries)).every(([id, item]) => state.cidFor[id] === item)
  return covered ? state.cid : null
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

const EMPTY = new Set()

const sendingIds = state => Object.values(state.held)
  .filter(held => held.status === SENDING).map(held => held.request.id)

// A press picked in a Submit still on its way: refused with it.
const pressesInSubmit = state => Object.values(state.held)
  .filter(held => held.status === RESTART_PRESSING && held.cid && held.cid === state.cid).map(held => held.request.id)

const heldPress = (entry, cid) => ({
  request: entry.request, index: entry.index, status: RESTART_PRESSING, answer: sentPart(entry).answer, ...(cid ? { cid } : {}),
})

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
    case 'tick':
      // The checklist: each request's approving option, picked or cleared.
      return action.requests.reduce((next, request) => edited(next, request, () => (
        { selected: action.on ? [approvingOption(request).id] : [] })), state)
    case 'rows':
      // A set card's ticks: the pull requests its Approve names.
      return edited(state, action.request, () => ({ rows: action.rows }))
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
      const drafts = { ...state.drafts }
      for (const entry of action.entries) {
        // A Restart now picked beside answers goes out with them: it reads as
        // pressed from this Submit, though its own request follows theirs.
        if (isRestartPress(entry)) {
          held[entry.id] = heldPress(entry, action.cid)
          continue
        }
        // The saved draft says it went out (`sent`), so a panel that starts
        // from saved drafts alone (the chat opened again or reloaded before
        // the response, or the chat's copy in another workspace world) never
        // takes it for typing left behind when its request closes. A reply
        // set aside was not sent and stays rescuable.
        if (drafts[entry.id] && !entry.replyAside) drafts[entry.id] = { ...drafts[entry.id], sent: true }
        // Shown as sent: what was sent, never a reply set aside.
        const sent = sentPart(entry)
        held[entry.id] = {
          request: entry.request, index: entry.index, status: SENDING, cid: action.cid, answer: sent.answer,
          files: sent.files.filter(file => file.status === 'done'),
        }
      }
      return { ...state, held, drafts, submitting: true, error: '', cid: action.cid, cidFor: cidCovers(action.entries) }
    }
    case 'submit_ok': {
      // Accepted: the answers' record, in the chat's same commit, stands
      // where they were; the block holds nothing of them. A list with no
      // record of its own (`keep`, the all-chats approvals) shows them as sent.
      const ids = sendingIds(state)
      const drafts = { ...state.drafts }
      for (const id of ids) delete drafts[id]
      const held = withoutHeld(state, ids)
      if (action.keep) for (const id of ids) held[id] = { ...state.held[id], status: SENT }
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
      // Unless the read after it found them not saved (`notRecorded`), such
      // answers most likely landed: their drafts keep `sent`, so while they
      // are unchanged their requests closing is no reason to move them to
      // the message box. Otherwise they were not saved, and are drafts again.
      const lost = action.code === 'failed' || action.code === 'offline'
      const drafts = { ...state.drafts }
      if (!lost || action.notRecorded) {
        for (const id of ids) {
          if (drafts[id]?.sent) { const { sent: _sent, ...draft } = drafts[id]; drafts[id] = draft }
        }
      }
      return { ...state, held: withoutHeld(state, [...ids, ...pressesInSubmit(state)]), changed, drafts, submitting: false, error: action.code, cid: lost ? state.cid : null }
    }
    case 'press': {
      const { [action.entry.id]: _note, ...notes } = state.notes
      return {
        ...state,
        notes,
        held: { ...state.held, [action.entry.id]: heldPress(action.entry, state.held[action.entry.id]?.cid) },
      }
    }
    case 'press_ok': {
      const { [action.id]: _sent, ...drafts } = state.drafts
      return { ...withHeld(state, action.id, { status: RESTART_REQUESTED }), drafts }
    }
    case 'press_recorded':
      // Its own record is drawn, so the block never takes the press back.
      return { ...state, held: withoutHeld(state, [action.id]) }
    case 'press_failed':
      // The chat was read once after the failure: either the press was
      // recorded, or the entry is shown again with what that read said.
      if (action.outcome === 'recorded') return ownerRequestsReducer(state, { type: 'press_ok', id: action.id })
      return { ...state, held: withoutHeld(state, [action.id]), notes: { ...state.notes, [action.id]: action.outcome } }
    case 'secret_done':
      return {
        ...state,
        held: { ...state.held, [action.entry.id]: { request: action.entry.request, index: action.entry.index, status: SECRET_DONE, secretStatus: action.status } },
      }
    default:
      return state
  }
}

/**
 * What the owner typed or attached for requests that closed without their
 * submit here (`ids`): the typed text, oldest entry first, and the uploaded
 * files, to move into the chat's message box. Only entries with something
 * typed or attached are named in `ids` of the result. A draft marked `sent`
 * went out with a Submit, so it and its files are not rescued.
 */
export function rescuedDrafts(ids, drafts, files) {
  const rescued = []
  const texts = []
  const moved = []
  const waiting = []
  for (const id of ids) {
    if (drafts[id]?.sent) continue
    const text = String(drafts[id]?.text || '').trim()
    const own = (files || []).filter(file => file.group === id && (file.status === 'done' || file.status === 'uploading'))
    if (!text && !own.length) continue
    rescued.push(id)
    if (text) texts.push(text)
    for (const file of own) (file.status === 'done' ? moved : waiting).push(file)
  }
  return { ids: rescued, text: texts.join('\n\n'), files: moved, waiting }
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
 * answered request, its `answer` and `files`, in the block's entry shape). The
 * requests of the block not answered there are drawn as their traces at the
 * replies that asked them (questionTracePlaces). A record saved before answers
 * kept their request (no `asked`) shows what it can: its picks as the chosen
 * options, its typed text.
 */
export function answeredBlockView(answers, attachments = []) {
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
      ...(asked?.changes ? { changes: asked.changes } : {}),
      ...(asked?.whole ? { whole: true } : {}),
      ...(Array.isArray(asked?.links) ? { links: asked.links } : {}),
      options,
      ...(asked?.multiple ? { multiple: true } : {}),
      ...(asked?.pull_set ? { pull_set: asked.pull_set } : {}),
    }
    const names = Array.isArray(item.files) ? item.files : []
    // A Restart now press: its one option picked, and what it has come to.
    const pressed = kind === 'restart' && typeof item.restart === 'string'
    return {
      id: request.id,
      index,
      request,
      state: SENT,
      ...(pressed ? { restartStatus: item.restart, restartReason: item.restart_reason } : {}),
      answer: {
        selected: pressed ? [RESTART_OPTION.id] : chosen, text: typeof item.text === 'string' ? item.text : '',
        ...(Array.isArray(item.rows) ? { rows: item.rows } : {}),
      },
      // A file names the request it answers; older records only its name.
      files: (Array.isArray(attachments) ? attachments : []).filter(file => names.includes(file?.name)
        && (!file.request_id || !asked?.id || file.request_id === asked.id)),
    }
  })
  return { entries }
}

/** Whether a transcript row is an answer's record (a hidden continuation
 * carrying `owner_answers`). */
export const isAnswerRecord = msg => Boolean(msg?.hidden)
  && ((Array.isArray(msg.owner_answers) && msg.owner_answers.length > 0)
    || (Array.isArray(msg.owner_unanswered) && msg.owner_unanswered.length > 0))

/** The record of the answers sent as `cid` in a read of their chat: their
 * transcript row (`record`), and whether they were saved at all (`saved`),
 * that row or their continuation still queued behind a running turn. */
export function answersSavedAs(chat, cid) {
  const record = (chat?.messages || []).find(msg => msg?.cid === cid && isAnswerRecord(msg))
  return { record, saved: Boolean(record) || (chat?.pending_messages || []).some(msg => msg?.cid === cid) }
}

/** After a Submit failed with `error`: when no verdict came back (a restart's
 * drain, a dropped connection), the answers may have landed, so `read` looks
 * once: true (saved), false (not), or null or a throw (not known). `error`
 * then says which, for the block (`answersRecorded`, `answersNotRecorded`). */
export async function noteLostAnswers(error, read) {
  const status = Number(error?.status)
  if (status >= 400 && status < 500) return
  const saved = await read().catch(() => null)
  error.answersRecorded = saved === true
  error.answersNotRecorded = saved === false
}

/** Whether a record is an approval the owner gave in a message they typed,
 * spent by a reply while it worked (`stage_owner_message_record`). */
export const isMessageApproval = msg => isAnswerRecord(msg) && msg.continuation_reason === 'owner_message_approval'

/** The ids the records in `messages` name: with `closures`, every request
 * they settle or close (an answer of any kind, an unanswered closure);
 * otherwise only those settled in a way the block no longer draws (an
 * answer, a confirmed Restart now press, a secure input). A reply that left
 * its request open (`left_open`: words typed to an approval) does neither. */
function recordIds(messages, closures) {
  const ids = new Set()
  for (const msg of messages || []) {
    if (!isAnswerRecord(msg)) continue
    for (const item of msg.owner_answers || []) {
      if (item?.left_open) continue
      const settles = closures || item?.kind !== 'restart' || typeof item.restart === 'string'
      if (settles && item?.asked?.id) ids.add(String(item.asked.id))
    }
    if (closures) for (const asked of msg.owner_unanswered || []) if (asked?.id) ids.add(String(asked.id))
  }
  return ids
}

/** The requests the answer records `records` show settled: an answer, a
 * Restart now press (in the record of the answers sent with it, in its own, or,
 * from an earlier release, on the continuation reporting its restart) or a
 * secure input (whose settlement writes its own record). */
export function recordedSettlementIds(records) {
  return [...recordIds(records, false)].sort()
}

/** What the block no longer draws because `records` show it: the settled
 * requests (recordedSettlementIds) and each recorded Submit's cid. */
export function recordedSettlements(records) {
  const cids = (records || []).filter(msg => isAnswerRecord(msg) && msg.cid).map(msg => String(msg.cid))
  return [...recordedSettlementIds(records), ...cids]
}

/** Answers' records the server has saved, by cid, whether or not the loaded
 * transcript has them. An answer given while another turn runs or is about to
 * start waits in the chat's queue (`pending_messages`), for as long as that
 * turn takes, and joins the transcript only when its own turn starts. `data`
 * is a newer server value: a queue or a transcript it carries adds its
 * records, and one that carries both and has neither (the row is gone, or
 * outside this window) drops it. A value older than one already applied is
 * never passed, so a slow read begun before a Submit drops nothing. */
export function savedAnswerRecords(kept, data) {
  const queued = Array.isArray(data?.pending_messages) ? data.pending_messages : null
  const saved = Array.isArray(data?.messages) ? data.messages : null
  if (!queued && !saved) return kept
  const listed = new Map([...(queued || []), ...(saved || [])]
    .filter(row => row?.cid && isAnswerRecord(row)).map(row => [String(row.cid), row]))
  const next = new Map([...kept].filter(([cid]) => !(queued && saved) || listed.has(cid)))
  // Only what waited is remembered: a transcript's other records are its own.
  for (const [cid, row] of listed) {
    if (next.has(cid) || queued?.includes(row)) next.set(cid, next.get(cid) || row)
  }
  return next.size === kept.size && [...next].every(([cid, row]) => kept.get(cid) === row) ? kept : next
}

/** `messages` with the saved answer records it does not hold yet after its
 * last row, for what draws or places answers only (`recordPlaces` draws each
 * at the reply it was answered at; nothing else may count these rows). A
 * window that is not the latest shows only those whose reply it holds. */
export function withSavedAnswerRecords(messages, saved, { hasUnloadedNewer = false, rootOf } = {}) {
  if (!saved?.size) return messages
  const has = new Set(messages.map(msg => msg?.cid).filter(Boolean).map(String))
  const missing = [...saved].filter(([cid, row]) => !has.has(cid)
    && (!hasUnloadedNewer || messages.some(msg => rootOf(msg) === row.owner_block_run_id)))
  return missing.length ? [...messages, ...missing.map(([, row]) => row)] : messages
}

/** The Restart now presses this tab made that its block still holds (`held`,
 * the block's local record): `{ id, cid, status }`, `cid` naming the Submit a
 * press went out with, absent for one made alone. */
export const heldPresses = held => Object.values(held).filter(item => PRESSED.has(item.status))
  .map(({ request, cid, status }) => ({ id: request.id, cid, status }))

/** `messages` with each press this tab holds drawn in one place, whatever
 * its saved record says yet.
 *
 * Sent with a Submit, it is in that Submit's record, as the server projects
 * it once it has the press (`project_restart_records`): the answers' record
 * arrives before the press that follows it and lists the restart as not
 * answered, so drawn as saved the one block would split into the record and
 * the restart, then join again. The server gives it its own record instead
 * when something was written between the two; then that one shows it.
 *
 * Made alone, it stays in the block while that still draws questions at the
 * reply it was pressed at (`openAt`, the reply the block sits at; undefined
 * when it draws none), and its own record waits, for the same reason; the block reads
 * what became of it from `pressOutcomes`. */
export function withPressesInRecords(messages, presses, { openAt } = {}) {
  if (!presses.length) return messages
  const ownRecord = id => messages.some(msg => msg?.cid === pressRecordCid(id))
  let changed = false
  const next = messages.map(msg => {
    if (!isAnswerRecord(msg)) return msg
    if (openAt !== undefined && (msg.owner_block_run_id ?? null) === openAt && presses.some(press => !press.cid && msg.cid === pressRecordCid(press.id))) {
      changed = true
      const { owner_answers: _answers, owner_unanswered: _listed, ...row } = msg
      return row
    }
    const mine = presses.filter(press => press.cid && press.cid === msg.cid && !ownRecord(press.id))
    const pressed = (msg.owner_unanswered || []).filter(asked => mine.some(press => press.id === asked?.id))
    if (!pressed.length) return msg
    changed = true
    const { owner_unanswered: listed, ...record } = msg
    const rest = listed.filter(asked => !pressed.includes(asked))
    return { ...record, ...(rest.length ? { owner_unanswered: rest } : {}), owner_answers: [...(msg.owner_answers || []),
      ...pressed.map(asked => ({ kind: 'restart', prompt: asked.prompt, restart: mine.find(press => press.id === asked.id).status, asked }))] }
  })
  return changed ? next : messages
}

// The server's cid for the record of a press made alone (`stage_press_record`).
const pressRecordCid = id => `restart-press:${id}`

/** What the saved records say became of the presses made alone, by request
 * id: `{ restartStatus, restartReason }`. */
export function pressOutcomes(messages, presses) {
  const outcomes = {}
  for (const { id } of presses.filter(press => !press.cid)) {
    const answer = messages.find(msg => msg?.cid === pressRecordCid(id))?.owner_answers?.find(item => item?.asked?.id === id)
    if (answer) outcomes[id] = { restartStatus: answer.restart, restartReason: answer.restart_reason }
  }
  return outcomes
}

/** Shown requests a newer projection closed, kept (by id) until the record
 * the same server commit wrote reaches this view. A projection without
 * messages (a runtime read, the stream's event) can close a request a frame
 * or a run before any read brings that record, and the trace at the reply
 * that asked it must not blink out meanwhile. The server writes a record for
 * every shown request it closes (an answer, a press, a secret's settlement,
 * a withdrawal or resolution), so each one lands. A request listed again is
 * open, not closed; a hidden list (a barring card) closes nothing. */
export function closedAwaitingRecord(kept, previous, incoming) {
  const open = new Set((incoming?.requests || []).map(request => request.id))
  const next = new Map([...kept].filter(([id]) => !open.has(id)))
  if (!incoming?.hidden) {
    for (const request of previous?.requests || []) {
      if (!open.has(request.id)) next.set(request.id, request)
    }
  }
  return next.size === kept.size && [...next.keys()].every(id => kept.has(id)) ? kept : next
}

/** The ids of the requests the records in `messages` settle or close. */
export const recordedRequestIds = messages => recordIds(messages, true)

/** `closed` (closedAwaitingRecord) without the requests `messages` now
 * records: kept only until their record lands, so a later history window
 * never draws one from memory. */
export function withoutRecorded(closed, messages) {
  if (!closed?.size) return closed
  const recorded = recordedRequestIds(messages)
  const next = new Map([...closed].filter(([id]) => !recorded.has(String(id))))
  return next.size === closed.size ? closed : next
}

/** The trace sources besides the records: the open requests, then those
 * closed whose record `messages` does not hold yet (closedAwaitingRecord). */
export function traceRequests(requests, closed, messages) {
  const waiting = [...(withoutRecorded(closed, messages)?.values() || [])]
    .filter(request => !(requests || []).some(open => open.id === request.id))
  return waiting.length ? [...(requests || []), ...waiting] : requests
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

/** The block's one placement, which every consumer reads: the panel, the
 * traces, the nudge and the reply footers. `at` is the row the block follows
 * (null: the end of the loaded window).
 *
 * Unpinned, the block follows the last loaded row of the server's block site
 * (`owner_block_run_id`): the latest reply that no longer runs, which the
 * server moves whenever a run leaves running (an end, Stop, a failure, or a
 * park, whose reply never grows). The client never infers it from its own run
 * state, so a reload and a second tab agree. A site with no loaded reply row (unknown, a
 * run that failed before replying, outside this window) is the window's end.
 * Pinned (the owner is in the block), it stays at the reply it
 * was pinned to, and only then claims that reply as its answers' site.
 *
 * `detached`: a history window that is not the latest draws no unpinned
 * block. `identity` is what a new pin holds. */
export function ownerBlockPlacement({ messages, siteRunId = null, rootOf, pin = null, hasUnloadedNewer = false }) {
  if (pin) {
    return { at: ownerBlockIdentityIndex(messages, pin), identity: pin, claim: pin.runId ?? null, detached: false }
  }
  let at = null
  for (let i = messages.length - 1; siteRunId && i >= 0; i -= 1) {
    if (messages[i]?.role === 'assistant' && rootOf(messages[i]) === siteRunId) {
      at = i
      break
    }
  }
  return { at, identity: ownerBlockIdentity(messages, at, rootOf), claim: null, detached: hasUnloadedNewer }
}

/** A pin names a saved reply, never its mutable index in a history window. */
export function ownerBlockIdentity(messages, after, rootOf) {
  if (after == null) return { kind: 'before-first-reply' }
  const message = messages[after]
  return message?.id ? { kind: 'reply', id: message.id, runId: rootOf(message) } : { kind: 'before-first-reply' }
}

export function ownerBlockIdentityIndex(messages, identity) {
  if (identity?.kind === 'before-first-reply') return null
  const index = messages.findIndex(message => message?.id === identity?.id)
  return index < 0 ? null : index
}

/**
 * The block's tab-local state as one machine: its pin and the
 * answers this tab is sending (`sending`, request ids, from Submit's press
 * until its response: `send`, then `sent` whether accepted or not). While
 * answers are on their way the block minimises at once: they stay drawn in place, greyed, and the unanswered
 * entries fold into their trace in the press's own frame; the record that
 * the accepting response commits then replaces them. `folds` is false when
 * the owner is still in an unanswered entry: the block stays live while
 * its answers are on their way.
 *
 * The pin: `released`: the block sits at the server's site. `pinned`: the
 * owner is in the block, through any source (`panel`: focus inside it or a
 * press held on it, while the page is shown; `chooser`: the file chooser it
 * opened), and it stays at `at` (a saved reply's identity,
 * ownerBlockIdentity). `grace`: the last source let go; it still stays at
 * `at` until `until` (a wall-clock deadline, OWNER_BLOCK_GRACE_MS after the
 * let-go), or until a source engages again. `expire` ends a grace: the
 * chat's one timer sends it at the deadline, and a page shown again (whose
 * timers a hidden page may have paused) sends it with `now`, which ends only
 * a grace already past its deadline; an `engage` after the deadline starts a
 * new pin. A press withdrawn (a touch that became a scroll) is no let-go:
 * it returns to the grace it interrupted, to the same deadline (`resumed`),
 * and otherwise releases without grace.
 *
 * A pin holds the requests the block drew (`holds`: `engage` records the
 * live ids it is given, and while pinned, `hold` adds any the block draws
 * since); it counts only while one of them is still live (ownerPinHolds),
 * so requests asked after every one it held closed are placed at the
 * server's site, never at an old pin. An accepted Submit or Restart now
 * press (`submitted`) releases it at once, since a completed answer is no
 * blur to wait out, and the panel's own let-go that follows it then changes
 * nothing. A reload starts released.
 */
export const OWNER_BLOCK_GRACE_MS = 30000
const NOTHING_SENDING = Object.freeze([])
const NOTHING_HELD = Object.freeze([])
export const OWNER_PIN_RELEASED = Object.freeze({ phase: 'released', at: null, until: null, resumed: null, holds: NOTHING_HELD, panel: false, chooser: false, sending: NOTHING_SENDING, folds: false })

const unpinned = state => ({ ...state, phase: 'released', at: null, until: null, resumed: null, holds: NOTHING_HELD })
const holdsAny = (state, live) => state.holds.some(id => live.includes(id))

/** Whether the pin keeps the block where it is: pinned or in grace, and
 * still holding a request that is live (`live`: the open requests' ids and
 * those on their way). */
export const ownerPinHolds = (state, live) => state.phase !== 'released' && holdsAny(state, live)

export function ownerPinReducer(state, event) {
  switch (event.type) {
    case 'engage': {
      const live = event.ids || NOTHING_HELD
      // A grace past its deadline, or a pin holding nothing live, is over.
      const over = state.phase !== 'released'
        && ((state.phase === 'grace' && event.now >= state.until) || !holdsAny(state, live))
      const from = over ? unpinned(state) : state
      // Focus found in the block when the page is shown again, while a turn
      // runs (`quiet`), only continues a pin that still holds: the owner was
      // away when that turn started, so it starts none.
      if (event.quiet && from.phase === 'released') return from
      if (from[event.source] && from.phase === 'pinned') return from
      const fresh = from.phase === 'released'
      // `resumed`: the deadline of the grace this engage interrupted, which a
      // withdrawn press returns to.
      return { ...from, [event.source]: true, phase: 'pinned', at: fresh ? event.at : from.at, until: null,
        resumed: from.phase === 'grace' ? from.until : from.resumed,
        holds: fresh ? [...live] : [...new Set([...from.holds, ...live])] }
    }
    case 'hold': {
      if (state.phase !== 'pinned' || !holdsAny(state, event.ids)) return state
      const added = event.ids.filter(id => !state.holds.includes(id))
      return added.length ? { ...state, holds: [...state.holds, ...added] } : state
    }
    case 'disengage': {
      if (!state[event.source]) return state
      const next = { ...state, [event.source]: false }
      if (state.phase !== 'pinned' || next.panel || next.chooser) return next
      if (!event.withdraw) return { ...next, phase: 'grace', until: event.now + OWNER_BLOCK_GRACE_MS, resumed: null }
      // A withdrawn press (a touch that became a scroll) is no press: the
      // grace it interrupted goes on to its deadline; with none, it releases.
      return next.resumed == null ? unpinned(next) : { ...next, phase: 'grace', until: next.resumed, resumed: null }
    }
    case 'submitted':
      return state.phase === 'released' && !state.panel ? state : { ...unpinned(state), panel: false }
    case 'expire':
      return state.phase === 'grace' && !(event.now < state.until) ? unpinned(state) : state
    case 'send':
      return { ...state, sending: event.ids, folds: event.folds !== false }
    case 'sent':
      return state.sending.length ? { ...state, sending: NOTHING_SENDING, folds: false } : state
    default:
      return state
  }
}

/** A resumed turn hides old open requests unless the owner is still working in the panel. */
export function ownerBlockAside({ ownerQueued = false, running = false, engaged = false }) {
  if (engaged) return false
  return ownerQueued || running
}

/** One chat-owned decision for the open entries and their saved-origin trace.
 * While the block has stepped aside (a turn runs, or the owner's own message
 * waits) or this tab's answers are on their way (`sending`, request ids, from
 * Submit's press), only what is being sent or was pressed is drawn: the open
 * entries fold away, and their saved-origin trace stands in for them
 * (questionTracePlaces), which the entries being sent, drawn in the block,
 * need not. */
export function ownerBlockPresentation({ aside = false, hidden = false, detached = false, sending = [], folds = true }) {
  const sentOnly = aside || (folds && sending.length > 0)
  return { aside, sentOnly, showOpenEntries: !sentOnly && !hidden && !detached, sending: detached ? [] : sending }
}

/** A pending (queued or steering) row that is the owner's own message and
 * still on its way to a turn: not a hidden carrier, an app's or a guest's
 * row, a failed send kept only for recovery, or a row a Stop holds. */
export const isOwnerPendingMessage = msg => Boolean(msg) && !msg.hidden && !msg.recoveryAvailable && !msg.held
  && msg.kind !== 'continuation' && msg.kind !== 'auto_continuation' && msg.kind !== 'side_question'
  && msg._initiated_by_app_id == null && msg._browser_grant_id == null

/** Safe read-only shape for a saved-origin historical mark; no secret fields. */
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

/**
 * Where each answer record is drawn (index of the row it follows). A record
 * carries the reply site where the block was answered. Its saved position
 * is the fallback for older records or when that reply is outside this page.
 * An approval given in a message answered no block: it stays where it was
 * saved, just above the reply that used it. The site it was saved with is the
 * last finished reply, which is above the message that approved it.
 * Rows from `savedCount` on are not in the transcript yet
 * (withSavedAnswerRecords): one whose reply is not loaded follows its last row.
 */
export function recordPlaces(messages, { rootOf, savedCount = messages.length }) {
  const places = new Map()
  const firstByRoot = new Map()
  const lastByRoot = new Map()
  messages.forEach((msg, i) => {
    const root = rootOf(msg)
    if (!root) return
    if (!firstByRoot.has(root)) firstByRoot.set(root, i)
    lastByRoot.set(root, i)
  })
  messages.forEach((msg, i) => {
    if (!isAnswerRecord(msg) || isMessageApproval(msg)) return
    const askedRun = typeof msg.owner_block_run_id === 'string' ? msg.owner_block_run_id : null
    if (askedRun) {
      const target = lastByRoot.get(askedRun) ?? -1
      if (target >= 0 && target !== i) {
        places.set(i, places.get(target) ?? target)
        return
      }
    }
    if (i >= savedCount) {
      places.set(i, savedCount - 1)
      return
    }
    // Old records only: the server no longer writes `answered_during_run`
    // (every record carries its site), but saved ones still place by it.
    const run = typeof msg.answered_during_run === 'string' ? msg.answered_during_run : null
    if (!run) return
    const first = firstByRoot.get(run) ?? -1
    if (first < 0 || first > i) return
    const target = beforeTurn(messages, first)
    if (target < i - 1) places.set(i, places.get(target) ?? target)
  })
  return places
}

/** One saved-origin trace per question. Open projections and answer/closure
 * records carry the original asking run; a record drawn at that same reply
 * replaces its trace, and so does the block while it draws one being sent or
 * a pressed restart (`pressed`, ids). No tab memory decides historical
 * placement. */
export function questionTracePlaces(messages, requests, panelAfter, presentation, { rootOf, places, pressed = [] }) {
  const panelVisible = presentation.showOpenEntries
  const drawnSending = new Set([...(presentation.sending || []), ...pressed])
  const lastByRoot = new Map()
  messages.forEach((msg, i) => { if (msg?.role === 'assistant' && rootOf(msg)) lastByRoot.set(rootOf(msg), i) })
  const answeredAtOrigin = new Set()
  messages.forEach((msg, i) => {
    if (!isAnswerRecord(msg)) return
    const recordAt = places.get(i) ?? i
    for (const answer of msg.owner_answers || []) {
      const asked = answer?.asked
      if (asked?.id && lastByRoot.get(asked.asking_run_id || msg.owner_block_run_id) === recordAt) answeredAtOrigin.add(asked.id)
    }
  })
  const items = new Map()
  messages.forEach((msg, i) => {
    if (!isAnswerRecord(msg)) return
    const recordAt = places.get(i) ?? i
    for (const answer of msg.owner_answers || []) {
      const asked = answer?.asked
      if (!asked?.id) continue
      const root = asked.asking_run_id || msg.owner_block_run_id
      const at = lastByRoot.get(root)
      if (at != null && recordAt !== at) items.set(asked.id, { at, asked: askedItem(asked) })
    }
    for (const asked of msg.owner_unanswered || []) {
      if (!asked?.id) continue
      const root = asked.asking_run_id || msg.owner_block_run_id
      const at = lastByRoot.get(root)
      if (at != null) items.set(asked.id, { at, asked: askedItem(asked) })
    }
  })
  for (const request of requests || []) {
    const at = lastByRoot.get(request.asking_run_id)
    if (at == null) continue
    if ((panelVisible || drawnSending.has(request.id)) && panelAfter === at) items.delete(request.id)
    else items.set(request.id, { at, asked: askedItem(request) })
  }
  for (const id of answeredAtOrigin) items.delete(id)
  const byPlace = new Map()
  for (const { at, asked } of items.values()) {
    const list = byPlace.get(at) || []
    list.push(asked)
    byPlace.set(at, list)
  }
  return byPlace
}

/** The transcript's rows (one array per message) with each answer record
 * moved to its place (recordPlaces). */
export function withRecordsInPlace(rows, places) {
  if (!places.size) return rows
  const buckets = new Map()
  const moved = new Set()
  const beforeFirst = []
  for (const [i, target] of places) {
    if (target < 0) beforeFirst.push(...rows[i])
    else {
      const group = buckets.get(target) || []
      group.push(...rows[i])
      buckets.set(target, group)
    }
    moved.add(i)
  }
  return rows.map((row, i) => {
    const base = moved.has(i) ? [] : row
    const group = buckets.get(i)
    if (i === 0) return [...beforeFirst, ...base, ...(group || [])]
    return group ? [...base, ...group] : base
  })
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
  const items = Array.isArray(block) ? block : [block]
  if (!footers?.size) return (after == null ? rows : [...rows.slice(0, after + 1), items, ...rows.slice(after + 1)]).flat()
  return [...(after != null && after < 0 ? items : []),
    ...rows.flatMap((row, i) => [...row, ...(i === after ? items : []), ...(footers.has(i) ? [footers.get(i)] : [])])]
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
