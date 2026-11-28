/* What each entry of a request-list card is, and what a card shows of it. */

// A request-list card (block.input_requests) holds one entry per owner-input
// request. Questions and approvals are answered together by the card's shared
// Submit; a restart (Restart now) and a secret (sealed fields) each settle on
// their own, and what they settled is recorded in the block's
// `request_states`, keyed by request id. A missing `kind` is a question.

export const QUESTION = 'question'
export const APPROVAL = 'approval'
export const RESTART = 'restart'
export const SECRET = 'secret'


export function entryKind(entry) {
  return [APPROVAL, RESTART, SECRET].includes(entry?.kind) ? entry.kind : QUESTION
}


/**
 * The settled state of each entry: the server's record wins, and a state this
 * tab observed first (a response the block has not caught up with) fills in.
 */
export function mergedEntryStates(requestStates, localStates) {
  const server = requestStates && typeof requestStates === 'object' ? requestStates : {}
  const local = localStates && typeof localStates === 'object' ? localStates : {}
  return { ...local, ...server }
}


export function entryState(states, entry) {
  const state = entry?.id ? states?.[entry.id] : null
  return state && typeof state === 'object' && state.status ? state : null
}


/** The Restart now option the entry's platform action names, if it is well formed. */
export function restartEntryOption(entry) {
  const action = entry?.platform_action
  if (action?.type !== 'restart' || typeof action.restart_option_id !== 'string') return null
  return (entry.options || []).find(option => option?.id === action.restart_option_id) || null
}


/** The exact body fields of one Restart now press: nothing but this selection. */
export function restartPressSelection(entry) {
  const option = restartEntryOption(entry)
  return option && entry.id ? { [entry.id]: [option.id] } : null
}


/**
 * The answers the card's shared Submit (and its drafts) may carry. Choosing
 * Restart now on a restart entry is not an answer: only the entry's own
 * Continue sends it, as a press. A reply written on that entry is.
 */
export function sharedAnswerValues(questions, answers) {
  let shared = answers
  for (const entry of questions || []) {
    if (entryKind(entry) !== RESTART || !(entry.question in (answers || {}))) continue
    if (answers[entry.question] === '__other__') continue
    if (shared === answers) shared = { ...answers }
    delete shared[entry.question]
  }
  return shared
}


/**
 * One entry's submitted answer. The owner's card keys answers by prompt; an
 * agent or app answering the card may key them by request id, and the server
 * reads either (owner_input_requests.stage_card_answers).
 */
export function entryAnswer(answers, entry) {
  if (!answers || typeof answers !== 'object' || !entry) return undefined
  const byPrompt = answers[entry.question]
  if (byPrompt !== undefined && byPrompt !== null && byPrompt !== '') return byPrompt
  return entry.id ? (answers[entry.id] ?? byPrompt) : byPrompt
}


function answerGiven(value) {
  return Array.isArray(value) ? value.length > 0 : Boolean(value)
}


/** Whether an entry acts on its own (a secret, a restart) and is still unsettled. */
export function selfSettlingOpen(entry, { answers = {}, states = {} } = {}) {
  return [SECRET, RESTART].includes(entryKind(entry))
    && !entryState(states, entry) && !answerGiven(entryAnswer(answers, entry))
}


/**
 * The entries a card still shows. An open card shows every entry. Once the
 * card is no longer answerable it keeps only what was answered or settled on
 * it: the rest were never answered here and come back on the next card. A
 * card answered in part that is still the chat's open card (`offered`) also
 * keeps its unsettled secret and restart entries, which stay usable on it.
 */
export function shownEntries(questions, { answers = {}, states = {}, closed = false, offered = false } = {}) {
  if (!closed) return questions
  return questions.filter(entry => (
    entryState(states, entry) || answerGiven(entryAnswer(answers, entry))
    || (offered && selfSettlingOpen(entry, { answers, states }))
  ))
}


/** Apply one `input_request_settled` to the matching card in a list of blocks. */
export function applyRequestEntryState(blocks, { question_id: questionId, request_id: requestId, state }) {
  if (!Array.isArray(blocks) || !questionId || typeof requestId !== 'string'
      || !state || typeof state !== 'object') return blocks
  let changed = false
  const next = blocks.map(block => {
    if (block?.type !== 'question' || block.question_id !== questionId
        || block.input_requests !== true
        || !(block.questions || []).some(entry => entry?.id === requestId)) return block
    const current = block.request_states?.[requestId]
    if (current && current.status === state.status && current.outcome === state.outcome) return block
    changed = true
    return { ...block, request_states: { ...(block.request_states || {}), [requestId]: state } }
  })
  return changed ? next : blocks
}


/** The same, for every assistant message of a transcript. */
export function applyRequestEntryStateToMessages(messages, event) {
  if (!Array.isArray(messages)) return messages
  let changed = false
  const next = messages.map(message => {
    if (message?.role !== 'assistant' || !Array.isArray(message.blocks)) return message
    const blocks = applyRequestEntryState(message.blocks, event)
    if (blocks === message.blocks) return message
    changed = true
    return { ...message, blocks }
  })
  return changed ? next : messages
}


/**
 * The chat's two card markers after the stream shows a live card. A
 * request-list card becomes the open list card; any other card bars the
 * chat, and saving it retired the open list card, so that card stops being
 * answerable at once instead of at the next reconcile.
 */
export function cardMarkersAfterLiveCard(questionId, { inputRequests = false } = {}) {
  return inputRequests
    ? { openRequestCardId: questionId }
    : { liveQuestionId: questionId, openRequestCardId: null }
}


/**
 * Whether an open card holds the composer, and which card is answerable.
 * Only a barring card holds it: the chat's durable pending_question_id, or a
 * live streamed card before that marker persists. The open request-list card
 * is answerable beside a usable composer; a barring card wins over it (the
 * backend publishes a list card only when no barring card is open).
 */
export function openCardBarrier({ liveQuestionId = null, openRequestCardId = null, liveStreamQuestion = null }) {
  const barringStreamQuestion = liveStreamQuestion?.input_requests ? null : liveStreamQuestion
  return {
    hasPendingQuestion: Boolean(barringStreamQuestion) || Boolean(liveQuestionId),
    answerableQuestionId: liveQuestionId || openRequestCardId || liveStreamQuestion?.question_id || null,
  }
}


/** What one Restart now press sends: its fixed text and its one selection. */
export function restartPressMessage({ questionId, selectedOptions }) {
  return ['Restart now', undefined, {
    hidden: true,
    question_id: questionId,
    selected_options: selectedOptions,
    entryPress: true,
  }]
}


/**
 * What the chat detail says of one restart entry after a press that failed:
 * `recorded` (with the state the server saved), still `offered` on the open
 * card, or `gone` from it. An unreadable detail (null) counts as offered:
 * the server never dispatches a second press of the same restart, so another
 * deliberate press is safe.
 */
export function restartEntryOutcome(detail, questionId, requestId) {
  if (!detail) return { kind: 'offered' }
  const block = (detail.messages || [])
    .flatMap(message => (message?.role === 'assistant' ? message.blocks || [] : []))
    .find(candidate => candidate?.type === 'question' && candidate.question_id === questionId)
  const state = block?.request_states?.[requestId]
  if (state && typeof state === 'object' && state.status) return { kind: 'recorded', state }
  const entry = (block?.questions || []).find(candidate => candidate?.id === requestId)
  if (detail.open_request_card_id !== questionId || (entry && answerGiven(entryAnswer(block.answers, entry)))) {
    return { kind: 'gone' }
  }
  return { kind: 'offered' }
}


/**
 * Send one Restart now press, once: nothing resends it. On any failure read
 * the chat detail once and resolve to the state the server recorded, or
 * throw the failure marked with `restartPress` (`offered` or `gone`), which
 * picks the entry's message.
 */
export async function pressRestartOnce({ send, readDetail, questionId, requestId, selectedOptions }) {
  try {
    return await send(...restartPressMessage({ questionId, selectedOptions }))
  } catch (error) {
    const detail = await Promise.resolve().then(readDetail).catch(() => null)
    const recorded = restartEntryOutcome(detail, questionId, requestId)
    // A refused restart action stays on the card, but no press can run it.
    const outcome = recorded.kind !== 'recorded'
      && error?.status === 409 && error?.code === 'restart_action_conflict'
      ? { kind: 'gone' }
      : recorded
    if (outcome.kind === 'recorded') return { status: outcome.state.status, state: outcome.state }
    const failure = error instanceof Error ? error : new Error('Restart press failed')
    failure.restartPress = outcome.kind
    throw failure
  }
}
