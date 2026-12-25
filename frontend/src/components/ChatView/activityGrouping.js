import {
  bareControlName, effectiveToolName, isDistinctiveActivityTool, isRoutineTool, isViewedImageTool,
  serviceCallFailed,
} from './toolActivityLabel.js'
import { suppressedQuestionToolIndices } from './streamReducers.js'
import { withoutViews } from './markdown/replyViews.js'

/** The one display rule for agent work. Everything the agent does or receives
 * while working (tools, including peer messages; thinking; compact activity;
 * helper results) belongs to the activity stretch, within a message and across
 * hidden interruptions of one reply. Everything else keeps its own decided
 * visual block and is a boundary: prose, owner-input cards (questions, secure
 * input), errors and recovery, generated files, and the message-level Goal,
 * Wait, and continuation-cause cards. */
export function isAgentWorkBlock(item) {
  return item?.type === 'tool'
    || item?.type === 'thinking'
    || item?.type === 'activity'
    || item?.type === 'helper_result'
}

// Within one stretch, compact activity is merged separately and distinctive
// tools keep their own line; the rest folds into one disclosure.
export function isActivityRunEntry(entry) {
  const item = entry?.item
  return isAgentWorkBlock(item) && item.type !== 'activity' && !isDistinctiveActivityTool(item)
}

// A settled routine call, alone or as a saved reply's compact block whose every
// counted step is visible here and routine.
function isRoutineEntry(entry) {
  const item = entry?.item
  if (item?.type === 'tool') return isRoutineTool(item)
  if (item?.type !== 'activity' || !item.entries?.length) return false
  // A compact block that also carries a peer message or helper result is not
  // only bookkeeping: moving it would move that item above the answer too.
  if (item.positioned_entries?.length) return false
  return (!Number.isInteger(item.tool_count) || item.tool_count === item.entries.length)
    && item.entries.every(inner => isRoutineTool(inner?.item))
}

// Routine saves usually land after a reply's prose, where on their own they add
// a row below the answer that only says what was saved. In a settled reply, move
// each one back across that prose to just after the activity line before it, so
// the ordinary grouping folds it in, where it stays inspectable. Only prose is
// crossed: a card, image or any other block keeps the save after it, and a save
// with no activity before the prose keeps its place. Entries keep their idx (and
// so their keys). Render-only (MsgContent); pure, inputs are not mutated.
export function joinRoutineToActivity(entries) {
  const out = []
  let anchor = -1
  for (const entry of entries) {
    if (anchor >= 0 && anchor < out.length - 1 && isRoutineEntry(entry)) {
      anchor += 1
      out.splice(anchor, 0, entry)
      continue
    }
    out.push(entry)
    if (entry?.item?.type === 'activity' || isActivityRunEntry(entry)) anchor = out.length - 1
    else if (entry?.item?.type !== 'text') anchor = -1
  }
  return out
}

const MAX_OPERATION_RESOURCES = 128

function appOperationKey(item) {
  const activity = item?.type === 'tool' ? item.app_activity : null
  const key = typeof activity?.operation_key === 'string' ? activity.operation_key : ''
  const slug = typeof activity?.app_slug === 'string' ? activity.app_slug : ''
  return key && slug ? `${slug}\u0000${key}` : ''
}

function mergedResources(earlier, later) {
  const seen = new Set()
  const merged = []
  for (const resource of [...(earlier || []), ...(later || [])]) {
    const key = `${resource?.label}\u0000${resource?.intent || ''}`
    if (seen.has(key)) continue
    seen.add(key)
    merged.push(resource)
    if (merged.length >= MAX_OPERATION_RESOURCES) break
  }
  return merged
}

// An app pages one operation across several calls when its output must fit a
// provider's tool-output limit (e.g. Memory reading four notes in two calls).
// Receipts from the same app sharing an `operation_key` (see
// backend/app/agent_activity.py) are one operation, so they render as one row:
// it keeps the FIRST call's slot and key (no jump while later pages stream in)
// and shows the latest call's status and wording with every page's resources.
// Render-only (MsgContent): cold-transcript preparation must keep every stored
// block, or its prefix frames lose the later pages and shift later keys.
export function foldAppActivityOperations(entries) {
  const slotByKey = new Map()
  const folded = []
  for (const entry of entries) {
    const key = appOperationKey(entry?.item)
    const slot = key ? slotByKey.get(key) : undefined
    if (slot === undefined) {
      if (key) slotByKey.set(key, folded.length)
      folded.push(entry)
      continue
    }
    const first = folded[slot]
    const latest = entry.item.app_activity
    folded[slot] = {
      ...first,
      item: {
        ...first.item,
        status: entry.item.status,
        app_activity: {
          ...latest,
          resources: mergedResources(first.item.app_activity.resources, latest.resources),
        },
      },
    }
  }
  return folded
}

// A reply folds everything the agent did into one quiet line above its answer
// (owner choice, 2026-12-23): progress messages, thinking, reads, edits and
// commands, failed commands included. What the owner must see still stands on
// its own: Memory lookups, pictures, messages to and from other agents,
// notifications, helper results and a failed call to a connected service or
// app, plus every card, error and file (those are never agent work). While
// the reply runs, the line collects only finished steps: the current one and
// the progress messages stay on screen until the run ends.
const MESSAGE_CONTROLS = new Set(['send_agent_message', 'message_agent', 'read_agent_message', 'memory_search', 'memory_read'])

export function staysOutsideReplyFold(item) {
  if (item?.type === 'helper_result') return true
  if (item?.type !== 'tool' || isRoutineTool(item)) return false
  const name = effectiveToolName(item)
  return isDistinctiveActivityTool(item) || (name === 'PeerMessage' && !!item.peer_message) || name === 'NotifyControl'
    || MESSAGE_CONTROLS.has(bareControlName(item.tool)) || serviceCallFailed(item)
}

// The step a running reply is on: the tail the stream is still writing
// (presentAssistantActivity marks it), a tool that has not returned, or the
// reply's last step while the stream has yet to attach (`reply_tail_held`).
export const isLiveStep = item => !!item?.reply_activity_live || !!item?.reply_tail_held || item?.status === 'running'

export function foldsIntoReplyLine(item, live = false) {
  if (!isAgentWorkBlock(item) || staysOutsideReplyFold(item)) return false
  if (live && (isLiveStep(item) || item.reply_step_held)) return false
  // The server ends a compact run at each of those moments
  // (chat_transcript._stands_alone). A run cached before it did stays as it is.
  return item.type !== 'activity' || !(item.entries || []).some(entry => staysOutsideReplyFold(entry?.item))
}

// What the reader sees of a text block: a live block or a spoken companion is
// no prose, though what it draws keeps its place like anything else shown.
const proseOf = block => (block?.type === 'text' && typeof block.content === 'string' ? withoutViews(block.content) : '')
// Prose that shows a picture, an app, a live block or a link on its own line
// (which can draw a card) keeps its place.
const SHOWS_SOMETHING = /!\[[^\]]*\]\(|```mobius-(?:app|live)|^\s*\[[^\]]*\]\(\S+\)\s*$/m

// Closing up after an answer: thinking, saves, plans, and Goal, Wait, request and
// claim calls. None of it makes the prose before it a progress note.
const BOOKKEEPING = new Set([
  'GoalControl', 'WaitControl', 'AskControl', 'WorkClaim', 'MemoryControl', 'NoteControl', 'TodoWrite',
])

function isBookkeeping(item) {
  if (item.type === 'activity') {
    return !item.positioned_entries?.length && !!item.entries?.length
      && (!Number.isInteger(item.tool_count) || item.tool_count === item.entries.length)
      && item.entries.every(entry => isBookkeeping(entry?.item || {}))
  }
  return item.type === 'thinking' || isRoutineTool(item) || BOOKKEEPING.has(effectiveToolName(item))
}

// A real answer (a list, a table, several lines or a full paragraph) is not a
// progress note because a shorter sign-off ("Done.") came after it. A wrong
// guess here shows a note; it never hides an answer.
const FULL_PARAGRAPH = 160
const isFuller = (text, last) => text.length > last.length && (text.length >= FULL_PARAGRAPH || text.includes('\n'))

function foldSteps(item) {
  if (item.type !== 'activity') return 1
  const entries = item.entries || []
  const tools = Number.isInteger(item.tool_count) ? item.tool_count
    : entries.filter(entry => entry?.item?.type === 'tool').length
  // The run's entries keep one thought for all of them.
  const thoughts = Number.isInteger(item.thinking_count) ? item.thinking_count
    : entries.filter(entry => entry?.item?.type === 'thinking').length
  return tools + thoughts
}

const rowBlocks = message => Array.isArray(message.blocks) && message.blocks.length ? message.blocks
  : message.content ? [{ type: 'text', content: message.content, markdown_range: message.markdown_range }] : []

// A running reply that is waiting for the owner's answer. An `owner_input`
// call only records a request and returns; the agent works on.
const asksOwner = block => (block?.type === 'question' && !block.answers)
  || (block?.type === 'secure_input' && block.status === 'pending')
  || (block?.type === 'tool' && block.status === 'running'
    && ['AskUserQuestion', 'request_user_input'].includes(block.tool))

// Steps started together share one row and finish in any order. A finished one
// stays in that row until every step before it is done too; folding it from the
// middle would split the row in two, then join it again.
function holdBehindRunningSteps(seq) {
  let running = false
  for (const entry of seq) {
    const { block } = entry
    if (block?.type === 'text' && !block.content?.trim()) continue // an invisible separator
    if (!isAgentWorkBlock(block) || staysOutsideReplyFold(block)) running = false
    else if (block.status === 'running') running = true
    else if (running && !isLiveStep(block)) entry.block = { ...block, reply_step_held: true }
  }
}

/** The one line a reply's rows fold into, or null when nothing folds. Prose
 *  folds only once the run is over, and only when real work and then more
 *  prose follow it: the last prose (the answer), a fuller answer before a
 *  short sign-off, and prose leading into a card, an error or a
 *  Goal/Wait/continuation card stay. `live` keeps the current step out
 *  (foldsIntoReplyLine) and all prose on screen, and a step finished behind
 *  one still running in its row (`reply_step_held`); `holdTail` counts the last
 *  step as current when nothing has marked one yet. Folded prose is marked
 *  `reply_folded`; work is classified where it is drawn. `headKey` is the
 *  row that draws the line, at its first folded block. Pure. */
export function foldFinishedReply(rows, { live = false, holdTail = false } = {}) {
  const seq = []
  rows.forEach((row, at) => {
    const message = row.message
    if (message.hidden) return
    if (message.continuation_reason || message.wait_summaries?.length) seq.push({ boundary: true })
    // A question's own tool call is drawn as its card, never as a step.
    const blocks = rowBlocks(message)
    const asCard = suppressedQuestionToolIndices(blocks)
    blocks.forEach((block, index) => { if (!asCard.has(index)) seq.push({ at, index, block }) })
    if (message.goal_summaries?.length || message.wait_summaries?.length) seq.push({ boundary: true })
  })
  const held = live && holdTail && isAgentWorkBlock(seq.at(-1)?.block) ? seq.at(-1) : null
  if (held) held.block = { ...held.block, reply_tail_held: true }
  if (live) holdBehindRunningSteps(seq)
  // What the agent wrote between two pieces of real work is one message.
  const notes = []
  let last = ''
  let message = null
  let steps = 0
  let head = -1
  seq.forEach(({ block, boundary }, i) => {
    if (boundary) message = null
    else if (foldsIntoReplyLine(block, live)) {
      steps += foldSteps(block)
      if (head < 0) head = i
      if (message && !isBookkeeping(block)) message.workAfter = true
    } else if (block?.reply_step_held) {
      // Finished: counted now, though it waits in its row.
      steps += foldSteps(block)
    } else if (proseOf(block).trim()) {
      if (message?.workAfter) {
        notes.push(message)
        message = null
      }
      message ||= { at: [], text: '', speaks: false }
      message.at.push(i)
      const prose = proseOf(block)
      message.speaks ||= prose !== block.content
      message.text = `${message.text}\n${prose}`.trim()
      last = message.text
    } else if (!isAgentWorkBlock(block) && block?.type !== 'text') message = null
  })
  const folded = live ? []
    : notes.filter(({ text, speaks }) => !speaks && !SHOWS_SOMETHING.test(text) && !isFuller(text, last)).flatMap(({ at }) => at)
  if (folded.length && (head < 0 || folded[0] < head)) head = folded[0]
  if (head < 0) return null
  const marked = new Map()
  const mark = ({ at, index }, block) => {
    const blocks = marked.get(at) || [...rowBlocks(rows[at].message)]
    blocks[index] = block
    marked.set(at, blocks)
  }
  for (const i of folded) mark(seq[i], { ...seq[i].block, reply_folded: true })
  for (const entry of seq) {
    if (entry === held || entry.block?.reply_step_held) mark(entry, entry.block)
  }
  const visible = rows.filter(row => !row.message.hidden)
  return {
    rows: rows.map((row, at) => marked.has(at)
      ? { ...row, message: { ...row.message, blocks: marked.get(at) } } : row),
    headKey: rows[seq[head].at].key,
    steps,
    startedAt: visible[0].message.ts,
    endedAt: live ? undefined : rows.at(-1).message.run_ended_ts,
    live,
    waiting: live && seq.some(({ block }) => asksOwner(block)),
  }
}

function workedFor(ms) {
  const seconds = Math.round(ms / 1000)
  if (seconds < 60) return `${Math.max(1, seconds)}s`
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return `${minutes} min`
  const rest = minutes % 60
  return `${Math.floor(minutes / 60)} h${rest ? ` ${rest} min` : ''}`
}

/** "Worked for 2 min · 12 steps"; without both times, "Worked · 12 steps".
 *  Running, it counts up to `now` ("Working for 40s · 5 steps"); waiting on
 *  the owner it says so instead of claiming work. */
export function replyFoldLabel({ steps, startedAt, endedAt, live = false, waiting = false }, now = Date.now()) {
  const count = `${steps} ${steps === 1 ? 'step' : 'steps'}`
  if (waiting) return `Waiting for you · ${count}`
  const verb = live ? 'Working' : 'Worked'
  const end = live ? now : endedAt
  const timed = Number.isFinite(startedAt) && Number.isFinite(end) && end > startedAt
  return timed ? `${verb} for ${workedFor(end - startedAt)} · ${count}` : `${verb} · ${count}`
}

/** When a running line's label next changes: each second for the first
 *  minute, then each minute. */
export function replyFoldTick(startedAt, now = Date.now()) {
  const elapsed = Math.max(0, now - startedAt)
  return elapsed < 59_500 ? 1000 - ((elapsed + 500) % 1000) : 60_000 - ((elapsed + 500) % 60_000)
}

// Fold adjacent thinking/tool entries into the exact activity stretches shared
// by rendering and cold-transcript preparation. Distinctive tools stand alone;
// prose and other entries preserve their original interleave positions.
// Pure: entry objects are carried through unchanged.
export function groupActivityRuns(entries) {
  const nodes = []
  let run = []

  const flush = () => {
    if (run.length) nodes.push({ group: run })
    run = []
  }

  for (const entry of entries) {
    const type = entry?.item?.type
    // Some providers persist empty separator text blocks between reasoning and
    // tool events. They have no visible content, so treating them as prose
    // splits one coherent activity into repeated disclosure rows. Meaningful
    // prose remains a boundary; only a truly transparent separator disappears.
    const content = entry?.item?.content
    if (type === 'text' && typeof content === 'string' && !content.trim()) continue
    if (isDistinctiveActivityTool(entry?.item)) {
      flush()
      // Back-to-back image views share one line and one thumbnail strip.
      const last = nodes[nodes.length - 1]
      if (isViewedImageTool(entry.item) && last?.group?.every(prior => isViewedImageTool(prior.item))) {
        last.group.push(entry)
      } else {
        nodes.push({ group: [entry] })
      }
    } else if (isActivityRunEntry(entry)) {
      run.push(entry)
    } else {
      flush()
      nodes.push({ single: entry })
    }
  }
  flush()
  return nodes
}
