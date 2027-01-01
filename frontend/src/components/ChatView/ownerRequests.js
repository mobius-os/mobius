/* The owner-requests panel's model: one pure view of the chat's open requests and one reducer for what the owner does and what the network answers. */

import { mayAnswer, OWNER_VIEWER } from './chatPeople.js'

// The chat's open requests (`owner_requests`) are the server's projection;
// `local` is this tab's part: drafts, the files attached to them (`files`,
// the upload chips, each grouped by its request id), what it sent or pressed,
// and refusals.
// Every entry the panel draws has exactly one of these states.
export const OFFERED = 'offered' // open, nothing typed or picked
export const DRAFTED = 'drafted' // open, with an answer for this revision
export const UPDATED = 'updated' // open, with a draft typed for an older revision
export const CHANGED = 'changed' // the server refused an answer to this revision
export const WAITING = 'waiting' // open, for someone else in this shared chat to answer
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
const wentFromBlock = entry => WENT.has(entry.state)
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

const inChecklist = request => Boolean(approvingOption(request)) && !isSetCard(request)

/** A lone approval keeps its checklist shape from the first time it was
 * listed beside another approval. Never shrink an earlier typed reply to
 * that same request: each record sees only its own and earlier checklists. */
export function approvalHistory(records) {
  const listed = new Set()
  const byRecord = new Map()
  for (const [index, msg] of records.entries()) {
    if (!isAnswerRecord(msg)) continue
    const answered = (msg.owner_answers || []).map(item => item?.asked).filter(inChecklist)
    const asked = new Set([...answered, ...(msg.owner_unanswered || []).filter(inChecklist)].map(request => String(request.id)))
    if (asked.size > 1) for (const id of asked) listed.add(id)
    if (answered.length === 1 && listed.has(String(answered[0].id))) byRecord.set(index, String(answered[0].id))
  }
  return { listed: [...listed], byRecord }
}

/** The entries drawn together as the approvals checklist: every approval a
 * tick can answer, once there are at least two. One alone is an ordinary
 * entry, unless it was a row before (`listed`, approvalHistory). */
export function approvalChecklist(entries, listed = NONE_LISTED) {
  const list = entries.filter(entry => inChecklist(entry.request))
  return list.length > 1 ? list : list.filter(entry => listed.includes(entry.id))
}
const NONE_LISTED = []

/** What the entry's picks stand for now: none that were made for an older
 * wording or that the server refused. */
const standingPicks = entry => (entry.state === UPDATED || entry.state === CHANGED ? [] : entry.answer?.selected || [])

/** A PR set has its own rows; Select all never grants its ongoing permissions. */
export const isSetCard = request => Boolean(request?.pull_set)

// Whether the owner has unticked a row of a set card: its answer begun.
const unticked = (request, draft) => isSetCard(request) && Array.isArray(draft?.rows) && draft.rows.length < request.pull_set.rows.length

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

// A press on its way is recorded only by the Submit it went out with.
const isRecorded = (held, recorded) => recorded.has(held.status === SENDING ? held.cid : held.request.id)
  && (held.status !== RESTART_PRESSING || Boolean(held.cid))
const holdsEntry = (held, recorded) => Boolean(held) && !(LEAVES_WHEN_RECORDED.has(held.status) && isRecorded(held, recorded))
const recordedOnItsWay = (held, recorded) => ON_ITS_WAY.has(held?.status) && isRecorded(held, recorded)

/** Whether the block draws any entry (ownerRequestsView's), from the open
 * list, what this tab holds of it and the settlements already recorded. */
export function ownerBlockDraws(requests, held, recorded = EMPTY) {
  return (requests || []).some(request => request?.id && !recordedOnItsWay(held[request.id], recorded))
    || Object.values(held).some(item => holdsEntry(item, recorded))
}

/** Whether the owner is in the middle of answering: an open request holds a
 * pick, typed text or a file of theirs, or is one they are in (`worked`, ids:
 * workedEntryIds). One set aside ("Not now") counts only while they are in it. */
export function ownerBlockInUse(requests, local, worked = []) {
  return (requests || []).some(request => {
    if (!request?.id || local.held[request.id]) return false
    if (worked.includes(request.id)) return true
    if (request.muted || request.kind === 'secret' || local.drafts[request.id]?.sent) return false
    return openState(request, local) !== OFFERED || ownFiles(local, request).length > 0 || unticked(request, local.drafts[request.id])
  })
}

/** The requests whose entries in the block's row the owner is in: the one with
 * focus, and one whose own field holds text (a secure input's never leaves it). */
export function workedEntryIds(rowEl, active = globalThis.document?.activeElement) {
  return [...(rowEl?.querySelectorAll?.('[data-request-id]') || [])]
    .filter(entry => entry.contains(active)
      || [...entry.querySelectorAll('input:not([type="file"], [type="checkbox"])')].some(input => input.value))
    .map(entry => entry.dataset.requestId)
}

/**
 * What the panel shows: `entries` in place order, each `{ id, index, request,
 * state, answer, files, note }`, and the shared Submit's `{ visible, ready,
 * count, total, label }`. `answer` and `files` are what the entry shows as
 * picked, typed and attached: the draft while open, what is being sent while
 * it is sent. An answer on its way stays drawn even after a list that no
 * longer has it (the server publishes that list before the answer's
 * response), until its record is drawn (AnsweredBlock). A Restart now press or a secure input this tab settled stays where it was,
 * even after the projection drops it, until a record in the transcript shows
 * it (`recorded`, recordedSettlements: settled requests by id, and an answer
 * on its way by its own Submit's cid, since an earlier answer may have left
 * the same request open). `viewer` (chatPeople.js) is who looks: a question
 * for someone else is drawn, but holds nothing of theirs to edit or send.
 */
export function ownerRequestsView(requests, local, recorded = EMPTY, viewer = OWNER_VIEWER) {
  const open = (requests || []).filter(request => request?.id)
  const holds = held => holdsEntry(held, recorded)
  const recordedSend = id => recordedOnItsWay(local.held[id], recorded)
  const shown = new Set()
  const visible = open.filter(request => !recordedSend(request.id)).map(request => {
    const held = local.held[request.id]
    // A request asked again after this tab settled it shows as asked now.
    if (holds(held) && !(request.revision > held.request.revision)) {
      shown.add(request.id)
      return { id: request.id, request: held.request, state: held.status, answer: held.answer, files: held.files || [], secretStatus: held.secretStatus }
    }
    if (!mayAnswer(request.for, viewer)) return { id: request.id, request, state: WAITING, answer: null, files: [] }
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
  // Keep the optional restart below the other decisions. Restore in-flight
  // answers among those decisions first, even if the list has shrunk.
  const entries = visible.filter(entry => entry.request.kind !== 'restart')
  const restarts = visible.filter(entry => entry.request.kind === 'restart')
  const away = Object.values(local.held)
    .filter(held => holds(held) && !shown.has(held.request.id) && !open.some(request => request.id === held.request.id))
    .sort((a, b) => a.index - b.index)
  for (const held of away) {
    const entry = {
      id: held.request.id, request: held.request, state: held.status, answer: held.answer, files: held.files || [], secretStatus: held.secretStatus,
    }
    if (held.request.kind === 'restart') restarts.push(entry)
    else entries.splice(held.index, 0, entry)
  }
  entries.push(...restarts)
  // The checklist's approvals stand together, where the first of them was asked.
  const checklist = approvalChecklist(entries)
  if (checklist.length) {
    const at = entries.indexOf(checklist[0])
    const rest = entries.filter(entry => !checklist.includes(entry))
    entries.splice(0, entries.length, ...rest.slice(0, at), ...checklist, ...rest.slice(at))
  }
  entries.forEach((entry, index) => { entry.index = index })
  // Row ticks choose scope, not consent. Only an explicit Include beside
  // another approval makes the set an answer in the shared submission.
  const mixed = entries.some(entry => entry.request.kind === 'approval' && !isSetCard(entry.request) && isEditable(entry.state))
  const sets = entries.filter(entry => isSetCard(entry.request))
  for (const entry of sets) entry.sharedSet = mixed
  const answerable = entries.filter(entry => entry.request.kind !== 'secret' && isEditable(entry.state)
    && (!isSetCard(entry.request) || (entry.sharedSet && isApproved(entry))))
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
  if (count > 0 && mixed && sets.length && drafted.every(isApproved)) {
    const included = drafted.filter(entry => isSetCard(entry.request)).length
    const actions = count - included
    label = 'Approve ' + [actions && `${actions} action${actions === 1 ? '' : 's'}`,
      included && `${included} set${included === 1 ? '' : 's'}`].filter(Boolean).join(' + ')
  } else if (count > 0 && tickable.length > 1 && drafted.every(isApproved)) {
    label = count === tickable.length ? `Approve all ${count}` : `Approve ${count} of ${tickable.length}`
  }
  if (count === 0 && updated > 0) label = updated === 1 ? 'Edit the updated answer to send it' : 'Edit the updated answers to send them'
  if (local.submitting) label = 'Submitting…'
  else if (total === 0) label = 'Submitted'
  return {
    entries, drafted,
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

/** The record of a Submit on its way, in the server's shape (`owner_record`):
 * from the press on, what was sent is drawn as its record, in its place, and
 * the server's own row replaces it by `cid`. `sent` are the entries answered,
 * `left` those it leaves open, a restart pressed with it included
 * (withPressesInRecords). A guest `viewer`'s answers are theirs, as the
 * server's record says. */
export function sentRecord({ cid, sent, left, viewer = OWNER_VIEWER }) {
  const asked = ({ request }) => ({ ...request, prompt: request.prompt || request.secure_input?.title || '' })
  return {
    role: 'user', hidden: true, kind: 'continuation', continuation_reason: 'question_answer', content: '', cid, ts: Date.now(), sending: true,
    owner_answers: sent.map(entry => {
      const { answer, files } = sentPart(entry)
      return {
        key: entry.request.key, kind: entry.request.kind, prompt: entry.request.prompt, asked: asked(entry),
        chosen: answer?.selected || [], text: String(answer?.text || '').trim(),
        ...(Array.isArray(answer?.rows) ? { rows: answer.rows } : {}),
        files: files.filter(file => file.status === 'done').map(file => file.name),
        ...(viewer.role === 'guest' ? { author: viewer.handle } : {}),
      }
    }),
    ...(left.length ? { owner_unanswered: left.map(asked) } : {}),
    attachments: answerAttachments(sent),
  }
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
// (`edited`), but a standalone set's buttons send directly.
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
      // Emptying the set revokes inclusion. Ticking rows again is not consent.
      return edited(state, action.request, () => ({
        rows: action.rows,
        selected: action.include && action.rows.length ? [approvingOption(action.request).id] : [],
      }))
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
 * answered request, its `answer` and `files`, in the block's entry shape). A record saved before answers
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
      ...(asked?.for ? { for: asked.for } : {}),
    }
    const names = Array.isArray(item.files) ? item.files : []
    // A Restart now press: its one option picked, and what it has come to.
    const pressed = kind === 'restart' && typeof item.restart === 'string'
    return {
      id: request.id,
      index,
      request,
      state: SENT,
      // Only a shared chat's record says who answered.
      ...(asked?.for || item.author ? { answeredBy: { author: item.author, by: item.by } } : {}),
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

/** The requests the answer records `records` show settled: an answer, a
 * Restart now press (in the record of the answers sent with it, in its own, or,
 * from an earlier release, on the continuation reporting its restart) or a
 * secure input (whose settlement writes its own record). A reply that left
 * its request open (`left_open`: words typed to an approval) settles none. */
export function recordedSettlementIds(records) {
  const ids = new Set()
  for (const msg of records || []) {
    if (!isAnswerRecord(msg)) continue
    for (const item of msg.owner_answers || []) {
      if (item?.left_open || !item?.asked?.id) continue
      if (item.kind !== 'restart' || typeof item.restart === 'string') ids.add(String(item.asked.id))
    }
  }
  return [...ids].sort()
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
 * never passed, so a slow read begun before a Submit drops nothing. A record
 * whose own turn has started is marked `opened` (it stands above what that
 * turn writes, not behind it). */
export function savedAnswerRecords(kept, data) {
  const queued = Array.isArray(data?.pending_messages) ? data.pending_messages : null
  const saved = Array.isArray(data?.messages) ? data.messages : null
  if (!queued && !saved) return kept
  const listed = new Map([...(queued || []), ...(saved || [])]
    .filter(row => row?.cid && isAnswerRecord(row)).map(row => [String(row.cid), row]))
  const next = new Map([...kept].filter(([cid]) => !(queued && saved) || listed.has(cid)))
  // Only what waited is remembered: a transcript's other records are its own.
  for (const [cid, row] of listed) {
    const waits = queued?.includes(row)
    const record = next.get(cid) || (waits ? row : null)
    if (record) next.set(cid, waits || record.opened ? record : { ...record, opened: true })
  }
  return next.size === kept.size && [...next].every(([cid, row]) => kept.get(cid) === row) ? kept : next
}

/** The answers' records the transcript `messages` does not hold yet, for what
 * draws answers only (nothing else may count these rows): the saved ones, then
 * the Submit on its way (`sending`: `{ row, opens }`). `opening`: those whose
 * own turn has started or is about to, which end the transcript above what
 * that turn writes; `waiting`: those behind a running turn, below it. An older
 * history window has none. */
export function unlistedAnswerRecords(messages, saved, sending = null, { hasUnloadedNewer = false } = {}) {
  const records = [...(hasUnloadedNewer ? [] : saved.values()),
    ...(sending && !saved.has(sending.row.cid) ? [{ ...sending.row, opened: sending.opens }] : [])]
  const has = new Set(messages.map(msg => msg?.cid).filter(Boolean).map(String))
  const missing = records.filter(row => !has.has(String(row.cid)))
  return { opening: missing.filter(row => row.opened), waiting: missing.filter(row => !row.opened) }
}

/** Whether a waiting record was saved before `message`, the owner's on its way
 * to the running turn: the turn takes them in that order, so it is drawn above.
 * Until the message is `saved` it has only this device's time, and what waits
 * was there when it was sent. */
export const joinsTurnBefore = (row, message, saved) => Boolean(message)
  && (!saved || Number(row.ts) <= Number(message.ts))

/** The Restart now presses this tab made that its block still holds (`held`,
 * the block's local record): `{ id, cid, status }`, `cid` naming the Submit a
 * press went out with, absent for one made alone. */
export const heldPresses = held => Object.values(held).filter(item => PRESSED.has(item.status))
  .map(({ request, cid, status }) => ({ id: request.id, cid, status }))

/** `messages` with each press sent with a Submit drawn in that Submit's
 * record, as the server projects it once it has the press
 * (`project_restart_records`): the answers' record arrives before the press
 * that follows it and lists the restart as not answered, so drawn as saved
 * the one block would split into the record and the restart, then join
 * again. The server gives it its own record instead when something was
 * written between the two; then that one shows it. A press made alone always
 * has its own. */
export function withPressesInRecords(messages, presses) {
  if (!presses.length) return messages
  const ownRecord = id => messages.some(msg => msg?.cid === pressRecordCid(id))
  let changed = false
  const next = messages.map(msg => {
    if (!isAnswerRecord(msg)) return msg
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

/**
 * The reply a row placed after row `after` belongs to: the reply group
 * (`replyGroups`, by row index) ending at `after`, or followed by hidden rows
 * only up to it. What the chat places there (an answered block) is part of
 * that message, above its footer. `tail` is the last of the hidden rows after
 * the group, where its footer then goes. Null when `after` follows an owner's or another visible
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
