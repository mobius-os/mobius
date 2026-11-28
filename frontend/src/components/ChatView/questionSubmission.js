/** Resolve typed/selected input identically for single and multi-select cards. */
export function resolveQuestionAnswer(answer, otherText) {
  if (Array.isArray(answer)) {
    return answer.map(value => value === '__other__' ? otherText?.trim() || '' : value)
      .filter(Boolean).join(', ')
  }
  if (answer === '__other__') return otherText?.trim() || ''
  return answer || ''
}

/**
 * The group of a restored draft file whose question the card no longer asks.
 * It stays card-level and is sent untagged, but never answers a question, not
 * even a single-question card's. NUL keeps it apart from any question text.
 */
export const ORPHANED_FILE_GROUP = '\u0000orphaned'

/** An untagged legacy file has an unambiguous answer only on a single-question card. */
export function fileBelongsToQuestion(tag, question, questionCount) {
  return tag === question || (questionCount === 1 && tag == null)
}

/** The server `question` tag for a file group; orphaned and legacy files have none. */
export function fileQuestionTag(group) {
  return group == null || group === ORPHANED_FILE_GROUP ? undefined : group
}

/**
 * A restored draft file tagged for a question the card no longer asks would be
 * hidden yet still submitted, and the server refuses it; mark it orphaned.
 */
export function restoredQuestionFiles(files, questions) {
  const asked = new Set(questions.map(question => question.question))
  return files.map(file => (file.group == null || asked.has(file.group) ? file : { ...file, group: ORPHANED_FILE_GROUP }))
}

/**
 * Every question needs its own answer: text, a choice, or files belonging to
 * that question. Untagged legacy files count only when there is one question.
 */
export function questionAnswersReady(questions, answers, otherTexts, files) {
  return unansweredQuestions(questions, answers, otherTexts, files).length === 0
}

/** The questions that still need an answer, in card order. */
export function unansweredQuestions(questions, answers, otherTexts, files) {
  return questions.filter(question => !(
    Boolean(resolveQuestionAnswer(answers[question.question], otherTexts[question.question]))
    || files.some(file => fileBelongsToQuestion(file.group, question.question, questions.length))
  ))
}

/**
 * A multi-select answer with its typed text last, as a request-list card
 * sends it: the picks' labels, then ", ", then the typed text. The server
 * accepts that form beside the picks' ids (questions.typed_after_picks).
 */
export function typedLastAnswer(answer) {
  if (!Array.isArray(answer) || !answer.includes('__other__')) return answer
  return [...answer.filter(value => value !== '__other__'), '__other__']
}

/**
 * Derive explicit saved-option choices without interpreting custom answer text.
 * `typedBesidePicks` (a request-list card) also records the picks of a
 * multi-select question answered with picks and typed text, so the saved card
 * keeps the two apart; the answer must then carry its typed text last.
 */
export function questionOptionSubmission(questions, answers, { typedBesidePicks = false } = {}) {
  const selected_options = {}
  let closeOnlySelection = questions.length > 0
  for (const question of questions) {
    const answer = answers[question.question]
    const labels = Array.isArray(answer) ? answer : (answer ? [answer] : [])
    const choices = labels.map(label => label === '__other__'
      ? null
      : question.options?.find(option => option.label === label))
    // IDs describe the complete answer to one subquestion, not just a known
    // subset. Mixed custom input stays a normal answer; sending partial IDs
    // would falsely claim the text exactly matches those saved choices.
    const explicitOptions = choices.length > 0
      && choices.every(option => typeof option?.id === 'string')
    if (question.id && explicitOptions) {
      selected_options[question.id] = choices.map(option => option.id)
    } else if (typedBesidePicks && question.id && question.multiSelect
        && (question.kind || 'question') === 'question'
        && labels[labels.length - 1] === '__other__') {
      const picks = choices.slice(0, -1)
      if (picks.length > 0 && picks.every(option => typeof option?.id === 'string')) {
        selected_options[question.id] = picks.map(option => option.id)
      }
    }
    closeOnlySelection &&= Boolean(question.id) && explicitOptions
      && choices.every(option => option.on_answer === 'close')
  }
  return { selected_options, closeOnlySelection }
}


/**
 * What a submitted answer chose and what was typed: `{ chosen, typed }`, the
 * chosen option labels and the owner's own text. `recorded` means the card
 * saved its picks by option id (a request-list card's `selected_options`), and
 * that record alone says what was picked: text without a pick is typed, even
 * when it equals a label, so it stays in the reply box rather than lighting up
 * an option (on an approval, as if it were approved). Without a record a
 * label match is a pick, as older answers were sent.
 */
export function answeredParts(question, value, { recorded = false, ids = null } = {}) {
  const options = question?.options || []
  const text = typeof value === 'string' ? value : ''
  if (!options.length) return { chosen: [], typed: text }
  const labelOf = id => options.find(option => option.id === id)?.label
  if (recorded || Array.isArray(ids)) {
    const chosen = (Array.isArray(ids) ? ids : []).map(labelOf).filter(label => typeof label === 'string')
    if (!chosen.length) return { chosen: [], typed: recorded ? text : '' }
    const joined = chosen.join(', ')
    if (recorded && text !== joined && text.startsWith(`${joined}, `)) {
      return { chosen, typed: text.slice(joined.length + 2) }
    }
    return { chosen, typed: '' }
  }
  const isLabel = part => options.some(option => option.label === part)
  if (question.multiSelect) {
    const parts = text ? text.split(', ').map(part => part.trim()) : []
    return { chosen: parts.filter(isLabel), typed: parts.filter(part => !isLabel(part)).join(', ') }
  }
  return isLabel(text) ? { chosen: [text], typed: '' } : { chosen: [], typed: text }
}

/** One authoritative answer receipt survives local patching and stream replay. */
export function questionAnswerPatch(answers, disposition = {}) {
  return {
    answers,
    ...Object.fromEntries(['answer_turn', 'selected_options', 'platform_action', 'attachments']
      .filter(key => disposition?.[key] !== undefined)
      .map(key => [key, disposition[key]])),
  }
}
