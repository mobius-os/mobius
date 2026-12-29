import {
  effectiveToolName, isDistinctiveActivityTool, isRoutineTool, isViewedImageTool,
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
 * Wait, and continuation-cause cards. `work` stands for a run of steps only the
 * chat's owner is sent (backend reply_view.py): a guest sees that the agent
 * worked, never on what. */
export function isAgentWorkBlock(item) {
  return item?.type === 'tool'
    || item?.type === 'thinking'
    || item?.type === 'activity'
    || item?.type === 'helper_result'
    || item?.type === 'work'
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

// While the agent works, a reply shows everything as it arrives. Once the run
// ends, its work folds into one block above the answer (owner choice,
// 2026-12-25): progress messages, thinking and every step, including pictures
// it looked at, Memory lookups, messages to and from other agents and helper
// results. The answer, files, cards and errors are never agent work, so they
// stay; so does a failed call to a connected service or app, which the owner
// may need to act on.
export function staysOutsideReplyFold(item) {
  return item?.type === 'tool' && !isRoutineTool(item) && serviceCallFailed(item)
}

export function foldsIntoReplyLine(item) {
  if (item?.type === 'context_compaction') return true
  if (!isAgentWorkBlock(item) || staysOutsideReplyFold(item)) return false
  // The server ends a compact run at such a call (chat_transcript._stands_alone).
  // A run cached before it did stays as it is.
  return item.type !== 'activity' || !(item.entries || []).some(entry => staysOutsideReplyFold(entry?.item))
}

/** What an opened reply line lists. A `work` marker has nothing to open. */
export const listsInReplyLine = item => item?.type !== 'work'
  && (item?.reply_folded === true || foldsIntoReplyLine(item))

// What a text block says: a view is a control, not prose, though it
// keeps its place like anything else shown.
const proseOf = block => (block?.type === 'text' && typeof block.content === 'string' ? withoutViews(block.content) : '')
// Prose that shows a picture, an app, a live block or a link on its own line
// (which can draw a card) keeps its place.
const SHOWS_SOMETHING = /!\[[^\]]*\]\(|```mobius-(?:app|live)|^\s*\[[^\]]*\]\(\S+\)\s*$/m

// Closing up after an answer: thinking, saves, plans, and Goal, Wait, request and
// claim calls. None of it makes the prose before it a progress note.
const BOOKKEEPING = new Set([
  'GoalControl', 'WaitControl', 'AskControl', 'WorkClaim', 'MemoryControl', 'NoteControl', 'TodoWrite',
])

/** Another agent's message as the chat's activity shows it, not a tool call. */
export const isTimelineMail = item => item?.type === 'tool' && item.tool === 'PeerMessage'
  && typeof item.tool_use_id === 'string' && item.tool_use_id.startsWith('peer-')

// What reached the agent while it worked. It folds with the work but is not a
// step of it, so the block reads the same before the activity read places it.
const isArrival = item => item.type === 'helper_result' || isTimelineMail(item)

function isBookkeeping(item) {
  if (item.type === 'work') return item.minor === true
  if (item.type === 'activity') {
    // A saved run lists every kind of step it holds, though not every step.
    return !item.positioned_entries?.length && !!item.entries?.length
      && item.entries.every(entry => isBookkeeping(entry?.item || {}))
  }
  return item.type === 'thinking' || isRoutineTool(item) || BOOKKEEPING.has(effectiveToolName(item))
}

// A real answer (a list, a table, several lines or a full paragraph) is not a
// progress note because a shorter sign-off ("Done.") came after it. A wrong
// guess here shows a note; it never hides an answer.
const FULL_PARAGRAPH = 160
const isFuller = (text, last) => text.length > last.length && (text.length >= FULL_PARAGRAPH || text.includes('\n'))

// How many steps an item stands for; null when the chat's owner keeps that.
function foldSteps(item) {
  if (item.type === 'work') return null
  if (isArrival(item)) return 0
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

/** The one block a finished reply's rows fold into, or null when nothing folds.
 *  Prose folds only when real work and then more prose follow it: the last
 *  prose (the answer), a fuller answer before a short sign-off, and prose
 *  leading into a card, an error or a Goal/Wait/continuation card stay (a note
 *  whose work a Goal card then closed does not lead into it). Folded
 *  prose is marked `reply_folded`; work is classified where it is drawn. Pure. */
export function foldFinishedReply(rows) {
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
  // What the agent wrote between two pieces of real work is one message.
  const notes = []
  let last = ''
  let message = null
  let steps = 0
  let withheld = false
  seq.forEach(({ block, boundary }, i) => {
    if (boundary) message = null
    // A timeline marker travels with the work but neither counts as a step
    // nor separates prose into progress and answer.
    else if (block?.type === 'context_compaction') return
    else if (foldsIntoReplyLine(block)) {
      const counted = foldSteps(block)
      if (counted === null) withheld = true
      else steps += counted
      if (message && !isArrival(block) && !isBookkeeping(block)) message.workAfter = true
    } else if (proseOf(block).trim()) {
      if (message?.workAfter) {
        notes.push(message)
        message = null
      }
      message ||= { at: [], text: '', shows: false }
      message.at.push(i)
      const prose = proseOf(block)
      message.shows ||= prose !== block.content
      message.text = `${message.text}\n${prose}`.trim()
      last = message.text
    } else if (block?.type === 'goal_history' && message?.workAfter) {
      // A note already followed by work
      // led to that work, not to the Goal card that closed it.
    } else if (!isAgentWorkBlock(block) && block?.type !== 'text') message = null
  })
  if (!steps && !withheld) return null
  const marked = new Map()
  for (const { at, text, shows } of notes) {
    if (shows || SHOWS_SOMETHING.test(text) || isFuller(text, last)) continue
    for (const i of at) {
      const { at: row, index, block } = seq[i]
      const blocks = marked.get(row) || [...rowBlocks(rows[row].message)]
      blocks[index] = { ...block, reply_folded: true }
      marked.set(row, blocks)
    }
  }
  return {
    rows: rows.map((row, at) => marked.has(at)
      ? { ...row, message: { ...row.message, blocks: marked.get(at) } } : row),
    // Without the steps there is nothing to count, and only notes to open.
    steps: withheld ? null : steps,
    opens: !withheld || marked.size > 0,
    startedAt: rows.find(row => !row.message.hidden).message.ts,
    endedAt: rows.at(-1).message.run_ended_ts,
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
 *  Someone who isn't sent the steps reads "Worked for 2 min". */
export function replyFoldLabel({ steps, startedAt, endedAt }) {
  const count = steps === null ? '' : ` · ${steps} ${steps === 1 ? 'step' : 'steps'}`
  const timed = Number.isFinite(startedAt) && Number.isFinite(endedAt) && endedAt > startedAt
  return `Worked${timed ? ` for ${workedFor(endedAt - startedAt)}` : ''}${count}`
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
