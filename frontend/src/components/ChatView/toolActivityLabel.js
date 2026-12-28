import { imagePathFromInput } from './toolImageResult.js'
import { peerMessageCardModel } from './peerMessageCard.js'
import { appActivityLabel } from './appActivityCard.js'
import { runningBackgroundTask } from './toolTasks.js'
import { toolBlockFailed } from './toolResultFormat.js'

// Owner-facing activity labels for raw tool names. Collapsed summary lines
// (the activity-group header, a running tool's header) speak in activities —
// "Reading files", not "Read"/"Glob" — because tool names are implementation
// vocabulary the owner shouldn't need. The expanded detail view keeps the raw
// tool name + input, so exactly what ran stays inspectable.
//
// A Map, not an object literal: lookups must never walk the prototype chain
// (a tool named "constructor" would otherwise resolve to a function).
const ACTIVITY_LABELS = new Map([
  ['Read', 'Reading files'],
  ['Glob', 'Reading files'],
  ['Grep', 'Searching the code'],
  ['Edit', 'Editing code'],
  ['Write', 'Editing code'],
  ['MultiEdit', 'Editing code'],
  ['NotebookEdit', 'Editing code'],
  ['Bash', 'Running commands'],
  ['shell', 'Running commands'],
  ['WebFetch', 'Browsing the web'],
  ['WebSearch', 'Browsing the web'],
  ['TodoWrite', 'Planning'],
  ['ToolSearch', 'Planning'],
  ['Task', 'Working in the background'],
  ['Agent', 'Working in the background'],
  ['Workflow', 'Working in the background'],
  ['TaskOutput', 'Working in the background'],
  ['AskUserQuestion', 'Asking you'],
  ['Skill', 'Using skills'],
  // Image-viewing (owner ref 2026-07-17). Codex will emit ViewImage directly
  // once its ImageViewThreadItem is wired; a Claude image view is a Read of an
  // image file, mapped here by extension via effectiveToolName. Plural here —
  // the summary swaps to the singular "Viewing an image" for a lone one.
  ['ViewImage', 'Viewing images'],
  // Codex's built-in image generator; each picture shows after its step.
  ['ImageGen', 'Generating images'],
  ['ImageGenFailed', 'Generating images'],
  // Consulting the Memory app. A Bash call to its search script, classified by
  // the `recall` marker the backend stamps from the command — see
  // effectiveToolName. Uncountable, so it has no singular twin.
  ['MemoryRecall', 'Searching Memory'],
  ['PeerMessage', 'Exchanging messages'],
  // Möbius control tools (see controlToolName): helpers first, then the rest.
  ['HelperSpawn', 'Starting helpers'],
  ['HelperMessage', 'Messaging helpers'],
  ['HelperStop', 'Stopping helpers'],
  ['HelperList', 'Checking helpers'],
  ['GoalControl', 'Planning'],
  ['WaitControl', 'Setting a wait'],
  ['AskControl', 'Asking you'],
  ['WorkClaim', 'Coordinating'],
  ['PeerControl', 'Exchanging messages'],
  ['NotifyControl', 'Notifying you'],
  ['OpenControl', 'Opening it for you'],
  ['AppControl', 'Updating apps'],
  ['NoteControl', 'Saving notes'],
  ['ScreenControl', 'Taking screenshots'],
  ['ReadMore', 'Reading the rest of a result'],
  ['RestartControl', 'Asking to restart Möbius'],
  ['AppTool', 'Using app tools'],
  ['AppCheck', 'Checking apps'],
  ['MemoryControl', 'Using Memory'],
  ['ConnectionCheck', 'Checking connections'],
  // Provider-native housekeeping that otherwise shows its raw name.
  ['TaskStop', 'Stopping background work'],
  ['TaskCreate', 'Planning'],
  ['TaskUpdate', 'Planning'],
  ['TaskList', 'Planning'],
  ['TaskGet', 'Planning'],
  ['update_plan', 'Planning'],
  ['apply_patch', 'Editing code'],
])

// Past-tense twins for SETTLED lines — "Ran commands", not a "Running
// commands" frozen in time (the Codex idiom the owner asked for, 2026-07-16).
// The progressive map above stays the voice of anything still live.
const PAST_LABELS = new Map([
  ['Read', 'Read files'],
  ['Glob', 'Read files'],
  ['Grep', 'Searched the code'],
  ['Edit', 'Edited code'],
  ['Write', 'Edited code'],
  ['MultiEdit', 'Edited code'],
  ['NotebookEdit', 'Edited code'],
  ['Bash', 'Ran commands'],
  ['shell', 'Ran commands'],
  ['WebFetch', 'Browsed the web'],
  ['WebSearch', 'Browsed the web'],
  ['TodoWrite', 'Planned'],
  ['ToolSearch', 'Planned'],
  ['Task', 'Worked in the background'],
  ['Agent', 'Worked in the background'],
  ['Workflow', 'Worked in the background'],
  ['TaskOutput', 'Worked in the background'],
  ['AskUserQuestion', 'Asked you'],
  ['Skill', 'Used skills'],
  ['ViewImage', 'Viewed images'],
  ['ImageGen', 'Generated images'],
  // Generation failed, or the picture could not be attached: never claim it.
  ['ImageGenFailed', 'Tried to generate images'],
  ['MemoryRecall', 'Recalled from Memory'],
  ['PeerMessage', 'Exchanged messages'],
  ['HelperSpawn', 'Started helpers'],
  ['HelperMessage', 'Messaged helpers'],
  ['HelperStop', 'Stopped helpers'],
  ['HelperList', 'Checked helpers'],
  ['GoalControl', 'Planned'],
  ['WaitControl', 'Set a wait'],
  ['AskControl', 'Asked you'],
  ['WorkClaim', 'Coordinated'],
  ['PeerControl', 'Exchanged messages'],
  ['NotifyControl', 'Notified you'],
  ['OpenControl', 'Opened it for you'],
  ['AppControl', 'Updated apps'],
  ['NoteControl', 'Saved notes'],
  ['ScreenControl', 'Took screenshots'],
  ['ReadMore', 'Read the rest of a result'],
  ['RestartControl', 'Asked to restart Möbius'],
  ['AppTool', 'Used app tools'],
  ['AppCheck', 'Checked apps'],
  ['MemoryControl', 'Used Memory'],
  ['ConnectionCheck', 'Checked connections'],
  ['TaskStop', 'Stopped background work'],
  ['TaskCreate', 'Planned'],
  ['TaskUpdate', 'Planned'],
  ['TaskList', 'Planned'],
  ['TaskGet', 'Planned'],
  ['update_plan', 'Planned'],
  ['apply_patch', 'Edited code'],
])

// Singular twins for a ONE-occurrence activity: a lone Bash reads "Ran a
// command", not "Ran commands" (the Codex idiom — owner ref 2026-07-17).
// Keyed by the PLURAL label so Read+Glob (both "Reading files") share one
// singular, and the summary swaps to it only when exactly one tool produced
// that label. Uncountable activities (code, the web, planning) have no entry
// and are invariant.
const PRESENT_SINGULAR = new Map([
  ['Starting helpers', 'Starting a helper'],
  ['Messaging helpers', 'Messaging a helper'],
  ['Stopping helpers', 'Stopping a helper'],
  ['Running commands', 'Running a command'],
  ['Reading files', 'Reading a file'],
  ['Viewing images', 'Viewing an image'],
  ['Generating images', 'Generating an image'],
  ['Using skills', 'Using a skill'],
])
const PAST_SINGULAR = new Map([
  ['Started helpers', 'Started a helper'],
  ['Messaged helpers', 'Messaged a helper'],
  ['Stopped helpers', 'Stopped a helper'],
  ['Ran commands', 'Ran a command'],
  ['Read files', 'Read a file'],
  ['Viewed images', 'Viewed an image'],
  ['Generated images', 'Generated an image'],
  ['Tried to generate images', 'Tried to generate an image'],
  ['Used skills', 'Used a skill'],
])

// A small muted type glyph keyed off the FIRST activity in a settled line
// (terminal for commands, magnifier for search, …) — ActivityStretch maps
// these keys to inline SVGs. Type icons are informative structure, unlike a
// success checkmark, so they don't violate the no-success-iconography rule.
const ACTIVITY_ICONS = new Map([
  ['Read', 'files'],
  ['Glob', 'files'],
  ['Grep', 'search'],
  ['Edit', 'edit'],
  ['Write', 'edit'],
  ['MultiEdit', 'edit'],
  ['NotebookEdit', 'edit'],
  ['Bash', 'terminal'],
  ['shell', 'terminal'],
  ['WebFetch', 'web'],
  ['WebSearch', 'web'],
  ['TodoWrite', 'plan'],
  ['ToolSearch', 'plan'],
  ['AskUserQuestion', 'ask'],
  ['Skill', 'skill'],
  ['ViewImage', 'image'],
  ['ImageGen', 'image'],
  ['ImageGenFailed', 'image'],
  ['MemoryRecall', 'search'],
  ['AppActivity', 'sparkle'],
  ['PeerMessage', 'agents'],
  ['HelperSpawn', 'agents'],
  ['HelperMessage', 'agents'],
  ['HelperStop', 'agents'],
  ['HelperList', 'agents'],
  ['GoalControl', 'plan'],
  ['WaitControl', 'wait'],
  ['AskControl', 'ask'],
  ['WorkClaim', 'agents'],
  ['PeerControl', 'agents'],
  ['NotifyControl', 'notify'],
  ['OpenControl', 'sparkle'],
  ['AppControl', 'sparkle'],
  ['AppCheck', 'sparkle'],
  ['NoteControl', 'plan'],
  ['ScreenControl', 'image'],
  ['ReadMore', 'files'],
  ['RestartControl', 'restart'],
  ['AppTool', 'sparkle'],
  ['MemoryControl', 'memory'],
  ['ConnectionCheck', 'connector'],
  ['TaskStop', 'terminal'],
  ['TaskCreate', 'plan'],
  ['TaskUpdate', 'plan'],
  ['TaskList', 'plan'],
  ['TaskGet', 'plan'],
  ['update_plan', 'plan'],
  ['apply_patch', 'edit'],
])

// Möbius control tools arrive as `mcp__mobius_control__<tool>` (Claude) or
// `mobius_control:<tool>` (Codex). One owner-language activity per tool keeps
// raw MCP identifiers out of collapsed lines. A request_restart row normally
// yields to its restart card; a retained failed attempt still reads as words.
const CONTROL_PREFIXES = ['mcp__mobius_control__', 'mobius_control:']
const CONTROL_TOOLS = new Map([
  ['spawn_agent', 'HelperSpawn'],
  ['message_agent', 'HelperMessage'],
  ['stop_agent', 'HelperStop'],
  ['list_agents', 'HelperList'],
  ['promote_goal', 'GoalControl'],
  ['update_goal', 'GoalControl'],
  ['update_goal_tasks', 'GoalControl'],
  ['declare_wait', 'WaitControl'],
  ['wait_for_decision', 'WaitControl'],
  ['cancel_wait', 'WaitControl'],
  ['owner_input', 'AskControl'],
  ['request_question', 'AskControl'],
  ['request_approval', 'AskControl'],
  ['claim_agent_work', 'WorkClaim'],
  ['finish_agent_work', 'WorkClaim'],
  ['read_work_claim', 'WorkClaim'],
  ['list_agent_peers', 'PeerControl'],
  ['send_agent_message', 'PeerControl'],
  ['read_agent_message', 'PeerControl'],
  ['notify_owner', 'NotifyControl'],
  ['open_item', 'OpenControl'],
  ['request_secret', 'AskControl'],
  ['request_key', 'AskControl'],
  ['list_apps', 'AppCheck'],
  ['apply_app', 'AppControl'],
  ['checkpoint_chat', 'NoteControl'],
  ['screenshot', 'ScreenControl'],
  ['request_restart', 'RestartControl'],
  ['read_more', 'ReadMore'],
  ['read_goal', 'GoalControl'],
  ['request_deletion_confirmation', 'AskControl'],
  ['reflection_log_friction', 'NoteControl'],
  ['memory_search', 'MemoryControl'],
  ['memory_read', 'MemoryControl'],
  ['memory_remember', 'MemoryControl'],
  ['google_status', 'ConnectionCheck'],
])
// Controls whose row reads as the activity alone (their input is not a name).
const CATEGORY_ONLY = new Set([
  'HelperList', 'GoalControl', 'WaitControl', 'AskControl', 'WorkClaim', 'PeerControl',
  'NotifyControl', 'OpenControl', 'AppControl', 'AppCheck', 'NoteControl', 'ScreenControl', 'ReadMore',
  'MemoryControl', 'ConnectionCheck',
  // The input is the image prompt; the step reads as the activity alone.
  'ImageGen', 'ImageGenFailed',
  // Provider housekeeping whose input is an id, a patch or a task body.
  'TaskStop', 'TaskCreate', 'TaskUpdate', 'TaskList', 'TaskGet', 'update_plan', 'apply_patch',
])

// The bare control name (`update_goal`) for either provider's spelling.
export function bareControlName(name) {
  if (typeof name !== 'string') return null
  const prefix = CONTROL_PREFIXES.find(p => name.startsWith(p))
  return prefix ? name.slice(prefix.length) : null
}

export function controlToolName(name) {
  const bare = bareControlName(name)
  if (!bare) return null
  // Installed apps add their own tools to the same server as `<app>_<tool>`;
  // they read as app work rather than a raw identifier.
  return CONTROL_TOOLS.get(bare) || 'AppTool'
}

// Per-call wording for Möbius controls: the activity plus the one input value
// that says what this call did. The backend summarizes tool input as
// `key=value, key=value`; a helper tool's input is the helper's name.
const CONTROL_CALLS = new Map([
  ['promote_goal', ['Starting a Goal:', 'Started a Goal:', 'objective']],
  ['declare_wait', ['Setting a wait:', 'Set a wait:', 'description']],
  ['wait_for_decision', ['Setting a wait on another chat’s decision', 'Set a wait on another chat’s decision']],
  ['cancel_wait', ['Cancelling a wait', 'Cancelled a wait']],
  ['request_question', ['Asking you', 'Asked you']],
  ['request_approval', ['Asking for approval:', 'Asked for approval:', 'question']],
  ['request_secret', ['Asking for a secret:', 'Asked for a secret:', 'title']],
  ['request_key', ['Asking to use a key:', 'Asked to use a key:', 'key']],
  ['request_restart', ['Asking to restart Möbius', 'Asked to restart Möbius']],
  ['claim_agent_work', ['Claiming:', 'Claimed:', 'summary']],
  ['finish_agent_work', ['Settling a claim:', 'Settled a claim:', 'outcome']],
  ['read_work_claim', ['Reading a claim in full', 'Read a claim in full']],
  ['send_agent_message', ['Messaging another chat:', 'Messaged another chat:', 'body']],
  ['list_agent_peers', ['Checking other chats', 'Checked other chats']],
  ['read_agent_message', ['Reading a peer note in full', 'Read a peer note in full']],
  ['checkpoint_chat', ['Saving chat notes', 'Saved chat notes']],
  ['notify_owner', ['Notifying you:', 'Notified you:', 'title']],
  ['open_item', ['Opening it for you', 'Opened it for you']],
  ['list_apps', ['Checking apps', 'Checked apps']],
  ['apply_app', ['Applying app', 'Applied app', 'source_dir']],
  ['screenshot', ['Taking a screenshot of', 'Took a screenshot of', 'route']],
  ['read_goal', ['Reading the plan', 'Read the plan']],
  ['request_deletion_confirmation', ['Asking to confirm deletions', 'Asked to confirm deletions']],
  ['reflection_log_friction', ['Noting friction for Reflection', 'Noted friction for Reflection']],
  ['memory_search', ['Searching Memory for', 'Searched Memory for', 'query']],
  ['memory_read', ['Reading Memory notes', 'Read Memory notes']],
  ['memory_remember', ['Saving to Memory:', 'Saved to Memory:', 'fact']],
  ['google_status', ['Checking the Google connection', 'Checked the Google connection']],
])

// A screenshot's route, in the owner's words rather than a raw address. The
// Claude summary clips each argument at 60 characters with a trailing "…"
// (tool_summaries._clip), which can cut an app's slug or a percent escape in
// it: such a slug is not a name, so it reads "an app".
function screenshotTarget(route) {
  const raw = String(route || '').trim()
  const clipped = raw.endsWith('…')
  const value = clipped ? raw.slice(0, -1).trim() : raw
  if (!value) return ''
  if (value === '/' || value === '/shell' || value === '/shell/') return 'Möbius'
  const app = value.match(/^\/apps\/([^/?#]+)([/?#])?/)
  if (app) {
    if (clipped && !app[2]) return 'an app'
    let slug
    try { slug = decodeURIComponent(app[1]) } catch { return 'an app' }
    const words = slug.replace(/[-_]+/g, ' ').trim()
    return words ? words.charAt(0).toUpperCase() + words.slice(1) : 'an app'
  }
  if (/^\/shell\/?\?/.test(value)) {
    const params = new URLSearchParams(value.slice(value.indexOf('?') + 1))
    if (params.has('chat')) return 'a chat'
    if (params.has('app')) return 'an app'
    if (params.has('settings')) return 'Settings'
    return 'Möbius'
  }
  return 'a page'
}

function controlInputValue(input, key) {
  if (typeof input !== 'string' || !key) return undefined
  // Codex preserves JSON arguments; other providers use key=value summaries.
  // Read both here, including saved historical rows.
  try {
    const args = JSON.parse(input)
    if (args && typeof args === 'object' && !Array.isArray(args)) {
      return Object.hasOwn(args, key) ? args[key] : undefined
    }
  } catch { /* A provider's plain-text summary is not JSON. */ }
  const match = input.match(new RegExp(`(?:^|, )${key}=([\\s\\S]*?)(?=, [a-z_]+=|$)`))
  return match ? match[1].trim() : undefined
}

// `app_tool` runs an installed app's tool for a model that is not offered it
// directly; its row reads as the app's tool, not as the way it was reached.
function unwrapAppTool(tool) {
  if (bareControlName(tool?.tool) !== 'app_tool') return tool
  const name = controlInputValue(tool.input, 'tool')
  if (typeof name !== 'string' || !name) return tool
  const args = controlInputValue(tool.input, 'arguments')
  return {
    ...tool,
    tool: `${CONTROL_PREFIXES[0]}${name}`,
    input: args && typeof args === 'object' ? JSON.stringify(args) : args,
  }
}

// Tools merged in contract revision 2 keep the wording of the tool each form
// replaced, so a new call and a saved historical one read the same.
function controlForm(tool) {
  const bare = bareControlName(tool?.tool)
  const has = key => {
    const value = controlInputValue(tool?.input, key)
    return value != null && value !== '' && value !== false && value !== 'false'
  }
  let legacy = null
  if (bare === 'list_agents' && has('peers')) legacy = 'list_agent_peers'
  else if (bare === 'declare_wait' && has('decision')) legacy = 'wait_for_decision'
  else if (bare === 'declare_wait' && has('cancel')) legacy = 'cancel_wait'
  else if (bare === 'read_more' && has('message_id')) legacy = 'read_agent_message'
  else if (bare === 'read_more' && has('work_key')) legacy = 'read_work_claim'
  return legacy ? { ...tool, tool: `${CONTROL_PREFIXES[0]}${legacy}` } : tool
}

// A refused call can arrive as a successful transport with a nested error.
function requestError(output) {
  if (typeof output !== 'string' || output.length > 32768) return ''
  let fallback = ''
  try {
    const value = JSON.parse(output)
    if (value?.isError === true) fallback = 'Request refused.'
    const text = value?.content?.[0]?.text
    const error = value?.error || (text && JSON.parse(text)?.error)
    if (error?.message === 'reason must be a non-empty string') return 'The agent didn’t include a required reason.'
    if (typeof error?.message === 'string' && error.message.trim()) return error.message
    return error ? 'Request refused.' : fallback
  } catch { return fallback }
}

// Only the action and outcome belong on the folded line. Older compact reads
// lack even the operation: don't invent a new question in that case.
export function ownerInputAction(tool) {
  if (bareControlName(tool?.tool) !== 'owner_input') return null
  if (tool.request_summary) return tool.request_summary
  const op = summaryValue(tool.input, 'op') || 'unknown'
  const kind = summaryValue(tool.input, 'kind')
  const error = requestError(tool.output)
  const failed = !!error || tool.status === 'failed' || tool.observation?.outcome === 'failed'
    || toolBlockFailed(tool)
  return { op, kind, failed, error, count: 1 }
}

export function ownerInputAsked(tool) {
  const action = ownerInputAction(tool)
  if (!action) return null
  const text = key => summaryValue(tool.input, key)
  let options = controlInputValue(tool.input, 'options')
  if (typeof options === 'string') {
    try { options = JSON.parse(options) } catch { options = [{ label: options }] }
  }
  return {
    ...action, key: text('key'), prompt: tool.resolution_prompt || text('prompt'), context: text('context'),
    answer: action.op === 'resolve' ? text('answer') : '', source: text('source'), reason: text('reason'),
    options: (Array.isArray(options) ? options : [])
      .map(option => (typeof option === 'string' ? { label: option } : option))
      .filter(option => typeof option?.label === 'string')
      .map(option => ({ label: option.label, description: typeof option.description === 'string' ? option.description : '' })),
  }
}

// What an owner_input call did, in the owner's terms: by its op and the kind
// of request, never its op name or key. A call records one request; rows a
// stretch groups are counted per kind (ownerInputGroupLabels).
const OWNER_INPUT_KINDS = ['question', 'approval', 'restart', 'secret', 'edit_mode']
const OWNER_ASKS = {
  question: [['Asking a question', 'Asked a question'], ['Asking {n} questions', 'Asked {n} questions']],
  approval: [['Asking for approval', 'Asked for approval'], ['Asking for {n} approvals', 'Asked for {n} approvals']],
  restart: [['Asking for a restart', 'Asked for a restart'], ['Asking for {n} restarts', 'Asked for {n} restarts']],
  secret: [['Asking for a secure input', 'Asked for a secure input'], ['Asking for {n} secure inputs', 'Asked for {n} secure inputs']],
  edit_mode: [['Asking to change Möbius', 'Asked to change Möbius'], ['Asking {n} times to change Möbius', 'Asked {n} times to change Möbius']],
}
const OWNER_NOUNS = {
  question: ['a question', 'questions'],
  approval: ['an approval request', 'approval requests'],
  restart: ['a restart request', 'restart requests'],
  secret: ['a secure input request', 'secure input requests'],
  edit_mode: ['a request to change Möbius', 'requests to change Möbius'],
}
const OWNER_EDITS = {
  update: ['Updating', 'Updated'],
  withdraw: ['Withdrawing', 'Withdrew'],
}

function ownerInputPhrase(op, kind, count, running, failed = false) {
  if (op === 'resolve') {
    const verb = failed ? 'Could not record' : running ? 'Recording' : 'Recorded'
    if (failed && count > 1) return `${count} failed attempts to record an answer`
    return verb + (count > 1 ? ` ${count} answers` : ' an answer')
  }
  if (failed) return 'Request failed'
  if (op === 'unknown') return 'Question activity'
  const k = OWNER_INPUT_KINDS.includes(kind) ? kind : 'question'
  const tense = running ? 0 : 1
  if (op === 'list') return running ? 'Checking open questions' : 'Checked open questions'
  if (!Object.hasOwn(OWNER_EDITS, op)) return OWNER_ASKS[k][count > 1 ? 1 : 0][tense].replace('{n}', count)
  const noun = count > 1 ? `${count} ${OWNER_NOUNS[k][1]}` : OWNER_NOUNS[k][0]
  return `${OWNER_EDITS[op][tense]} ${noun}`
}

/** One owner_input call's row label: "Asked a question", "Asked for approval",
 * "Withdrew a question", "Recorded an answer". */
export function ownerInputLabel(tool) {
  const asked = ownerInputAction(tool)
  return asked && ownerInputPhrase(asked.op, asked.kind, asked.count, tool?.status === 'running', asked.failed)
}

/** The labels a stretch's owner_input calls add to its summary, counted per
 * op and kind in first-seen order: "Asked 2 questions", "Asked for approval". */
export function ownerInputGroupLabels(tools, running) {
  const groups = new Map()
  for (const tool of tools) {
    const asked = ownerInputAction(tool)
    if (!asked) continue
    const kind = OWNER_INPUT_KINDS.includes(asked.kind) ? asked.kind : 'question'
    const { op, failed } = asked
    const key = `${op}:${kind}:${failed}`
    const group = groups.get(key) || { op, kind, failed, count: 0 }
    group.count += asked.count
    groups.set(key, group)
  }
  return [...groups.values()].map(({ op, kind, count, failed }) => ownerInputPhrase(op, kind, count, running, failed))
}

/** The heading over an open request's trace, by what was asked: "Asked for
 * a restart", "Asked 2 questions"; mixed kinds read "Asked you 3 things". */
export function ownerAskedHeading(asked) {
  const items = Array.isArray(asked) ? asked : []
  const kinds = [...new Set(items.map(item => (OWNER_INPUT_KINDS.includes(item?.kind) ? item.kind : 'question')))]
  if (kinds.length > 1) return `Asked you ${items.length} things`
  return ownerInputPhrase('add', kinds[0] || 'question', items.length, false)
}

/** The icon for an open request's trace: a restart reads as one. */
export function ownerAskedIcon(asked) {
  const items = Array.isArray(asked) ? asked : []
  return items.length && items.every(item => item?.kind === 'restart') ? 'restart' : 'ask'
}

function summaryValue(input, key) {
  const value = controlInputValue(input, key)
  return typeof value === 'string' ? value.trim() : ''
}

function withDetail(verb, detail) {
  // Without a detail, drop the connective that introduced it.
  return detail ? `${verb} ${detail}` : verb.replace(/(?::| of| for)$/, '')
}

// A settled call that did not do its work. The compact row hides ToolBlock's
// exit chip, so its words carry the failure.
function callFailed(tool) {
  return tool?.status !== 'running'
    && (tool?.status === 'failed' || toolBlockFailed(tool) || !!requestError(tool?.output))
}

// Whether a call was sent with nothing in it. A tool offered on demand answers
// such a call with its instructions instead of running (connectors.
// needs_instructions, and `app_tool` without arguments). A compact history row
// carries no input at all, which says nothing either way.
function sentEmpty(input) {
  if (input == null) return false
  return typeof input === 'string' ? /^\s*(?:\{\s*\})?\s*$/.test(input) : !Object.keys(input).length
}

function goalCallLabel(tool) {
  const running = tool.status === 'running'
  const failed = !running && (tool.status === 'failed' || tool.output_exit_code > 0)
  const has = key => controlInputValue(tool.input, key) != null
  if (has('complete')) return running ? 'Completing the Goal' : failed ? 'Could not complete the Goal' : 'Completed the Goal'
  if (has('tasks')) return running ? 'Updating the plan' : failed ? 'Could not update the plan' : 'Updated the plan'
  if (has('next_action')) return running ? 'Leaving the next step' : failed ? 'Could not leave the next step' : 'Left the next step'
  if (failed) return 'Could not read the plan'
  return running ? 'Reading the plan' : 'Read the plan'
}

function appToolCallLabel(bare, input) {
  const [app, ...rest] = bare.split('_')
  // `search_search` reads "Search", not "Search search".
  if (rest[0] === app) rest.shift()
  const words = rest.join(' ')
  const first = typeof input === 'string'
    ? (input.match(/^[a-z_]+=([\s\S]*?)(?=, [a-z_]+=|$)/)?.[1] || '').trim()
    : ''
  const name = `${app.charAt(0).toUpperCase()}${app.slice(1)}${words ? ` ${words}` : ''}`
  return first ? `${name}: ${first}` : name
}

// The expanded row's title for a Möbius control call, or null for any other tool.
function controlCallLabel(block) {
  const tool = controlForm(unwrapAppTool(block))
  const bare = bareControlName(tool?.tool)
  if (!bare) return null
  const running = tool?.status === 'running'
  const failed = callFailed(tool)
  const input = tool?.input
  if (bareControlName(block.tool) === 'app_tool' && bare !== 'app_tool') {
    // Named alone, or with nothing in its arguments: it read how the tool
    // works, or may have, so the row never claims the tool's outcome.
    const args = controlInputValue(block.input, 'arguments')
    const name = appToolCallLabel(bare, '')
    if (args == null) return failed ? `${name} failed` : `${running ? 'Reading' : 'Read'} how to use ${name}`
    if (sentEmpty(args)) return failed ? `${name} failed` : name
  }
  if (bare === 'update_goal' || bare === 'update_goal_tasks') return goalCallLabel(tool)
  const call = CONTROL_CALLS.get(bare)
  if (call) {
    // "Saving to Memory failed": the attempt, never its outcome.
    if (failed) return `${withDetail(call[0], '')} failed`
    let detail = summaryValue(input, call[2])
    if (bare === 'apply_app') detail = detail.split('/').filter(Boolean).pop() || detail
    // A screenshot targets either a route or an app id; name whichever it used.
    if (bare === 'screenshot') {
      detail = screenshotTarget(detail)
      const appId = controlInputValue(input, 'app_id')
      if (!detail && appId != null && String(appId).trim()) detail = 'an app'
    }
    return withDetail(running ? call[0] : call[1], detail)
  }
  if (CONTROL_TOOLS.has(bare)) return null
  return failed ? `${appToolCallLabel(bare, '')} failed` : appToolCallLabel(bare, input)
}

// An unknown tool falls back to its raw name (then the generic 'Tool' for a
// missing name), so a new tool degrades to today's rendering, never a crash.
export function toolActivityLabel(name) {
  const service = connectorService(name)
  if (service) return `Using ${connectorServiceName(service)}`
  return ACTIVITY_LABELS.get(name) || name || 'Tool'
}

// Past-tense label, or null for a tool outside the map. The null (rather than
// the raw-name fallback) lets the summary joiner know the label is a plain
// English phrase it may lowercase mid-sentence — a raw tool name keeps its
// casing and is substituted by the caller.
export function toolActivityPastLabel(name) {
  const service = connectorService(name)
  if (service) return `Used ${connectorServiceName(service)}`
  return PAST_LABELS.get(name) || null
}

export function toolActivityIcon(name) {
  const service = connectorService(name)
  if (service) return CONNECTOR_SERVICES.get(service)?.[1] || 'connector'
  return ACTIVITY_ICONS.get(name) || 'dot'
}

// Given a PLURAL activity label, return its singular twin (or the label
// unchanged for an uncountable activity). The summaries call this only when a
// label was produced by exactly one tool in the stretch.
export function toolActivitySingular(label) {
  return PRESENT_SINGULAR.get(label) || label
}

export function toolActivityPastSingular(label) {
  return PAST_SINGULAR.get(label) || label
}

// One concrete child row inside an expanded activity stretch. The overview
// speaks in categories ("Ran commands"); the child names the exact operation
// in owner language ("Ran git status -sb") while the raw tool identifier stays
// available as a fallback for tools we do not know yet.
const INSTANCE_VERBS = new Map([
  ['Read', ['Reading', 'Read']],
  ['Glob', ['Reading', 'Read']],
  ['Grep', ['Searching for', 'Searched for']],
  ['Edit', ['Editing', 'Edited']],
  ['Write', ['Writing', 'Wrote']],
  ['MultiEdit', ['Editing', 'Edited']],
  ['NotebookEdit', ['Editing', 'Edited']],
  ['Bash', ['Running', 'Ran']],
  ['shell', ['Running', 'Ran']],
  ['WebFetch', ['Opening', 'Opened']],
  ['WebSearch', ['Searching the web for', 'Searched the web for']],
  ['ViewImage', ['Viewing', 'Viewed']],
  ['HelperSpawn', ['Starting helper', 'Started helper']],
  ['HelperMessage', ['Messaging helper', 'Messaged helper']],
  ['HelperStop', ['Stopping helper', 'Stopped helper']],
])

// What a helper call names: both providers summarize a helper call to the
// helper's name (tool_summaries.summarize_tool_input); older saved Codex rows
// keep JSON arguments with `name` or `helper`. A bare id is not a name, so the
// row falls back to "Messaged a helper".
const BARE_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
function helperDetail(input) {
  const read = key => {
    const value = controlInputValue(input, key)
    return typeof value === 'string' ? value.trim() : ''
  }
  let name = read('name') || read('helper')
  // The summary is the bare name, with no `key=` around it.
  if (!name && !/^[{]|^[a-z_]+=/.test(String(input || ''))) name = String(input || '').trim()
  return BARE_ID.test(name) ? '' : name
}

// Connected services' tools arrive as `mcp__mobius_connector_<n>_<service>__<tool>`
// (Claude) or `mobius_connector_<n>_<service>:<tool>` (Codex); any other MCP
// server's as `mcp__<server>__<tool>`. They read as the service, by name.
const CONNECTOR_PATTERNS = [
  /^mcp__mobius_connector_\d+_(.+?)__(.+)$/,
  /^mobius_connector_\d+_([^:]+):(.+)$/,
  /^mcp__(?!mobius_control__)(.+?)__(.+)$/,
]
const CONNECTOR_SERVICES = new Map([
  ['gmail', ['Gmail', 'mail']],
  ['google_calendar', ['Google Calendar', 'calendar']],
  ['google_drive', ['Google Drive', 'drive']],
])
function connectorTool(name) {
  if (typeof name !== 'string') return null
  for (const pattern of CONNECTOR_PATTERNS) {
    const match = name.match(pattern)
    if (match) return { service: match[1], tool: match[2] }
  }
  return null
}
/** A connected service or an app did not do what was asked, such as an email
 * that was not sent. The owner must see it. The agent's own commands and
 * Möbius's controls are its to retry, so those failures stay quiet. */
export function serviceCallFailed(item) {
  if (item?.type !== 'tool') return false
  const tool = unwrapAppTool(item)
  const bare = bareControlName(tool.tool)
  return !!(connectorTool(tool.tool) || (bare && !CONTROL_TOOLS.has(bare))) && callFailed(tool)
}
function connectorServiceName(service) {
  const known = CONNECTOR_SERVICES.get(service)
  if (known) return known[0]
  return service.split(/[_-]+/).filter(Boolean)
    .map(word => word.charAt(0).toUpperCase() + word.slice(1)).join(' ')
}
const CONNECTOR_KEY = 'Connector:'
// The service behind an activity name: effectiveToolName's `Connector:<service>`
// or a raw connector tool name (a helper's last tool arrives raw).
function connectorService(name) {
  if (typeof name !== 'string') return null
  if (name.startsWith(CONNECTOR_KEY)) return name.slice(CONNECTOR_KEY.length)
  return connectorTool(name)?.service || null
}

// Per-call wording for the services people connect most: [running, settled,
// the input field that says what this call was about].
const EMAIL_LABEL = ['Labelling an email', 'Labelled an email']
const CONNECTOR_CALLS = new Map([
  ['gmail', new Map([
    ['search_threads', ['Searching Gmail for', 'Searched Gmail for', 'query']],
    ['get_thread', ['Reading an email thread', 'Read an email thread']],
    ['get_message', ['Reading an email', 'Read an email']],
    ['create_draft', ['Drafting an email:', 'Drafted an email:', 'subject']],
    ['update_draft', ['Updating a draft:', 'Updated a draft:', 'subject']],
    ['get_draft', ['Reading a draft', 'Read a draft']],
    ['list_drafts', ['Checking drafts', 'Checked drafts']],
    ['send_message', ['Sending an email:', 'Sent an email:', 'subject']],
    ['reply', ['Replying to an email', 'Replied to an email']],
    ['forward', ['Forwarding an email', 'Forwarded an email']],
    ['list_labels', ['Checking Gmail labels', 'Checked Gmail labels']],
    ['create_label', ['Adding a Gmail label', 'Added a Gmail label', 'name']],
    ['update_label', ['Updating a Gmail label', 'Updated a Gmail label', 'name']],
    ['list_filters', ['Checking Gmail filters', 'Checked Gmail filters']],
    ['label_message', EMAIL_LABEL],
    ['label_thread', EMAIL_LABEL],
    ['unlabel_message', EMAIL_LABEL],
    ['unlabel_thread', EMAIL_LABEL],
    ['update_message_labels', EMAIL_LABEL],
    ['apply_sensitive_message_label', EMAIL_LABEL],
    ['apply_sensitive_thread_label', EMAIL_LABEL],
    ['trash_message', ['Moving an email to the bin', 'Moved an email to the bin']],
    ['trash_thread', ['Moving an email to the bin', 'Moved an email to the bin']],
    ['untrash_message', ['Restoring an email', 'Restored an email']],
    ['untrash_thread', ['Restoring an email', 'Restored an email']],
    ['mark_message_spam', ['Marking an email as spam', 'Marked an email as spam']],
    ['mark_thread_spam', ['Marking an email as spam', 'Marked an email as spam']],
    ['unmark_message_spam', ['Marking an email as not spam', 'Marked an email as not spam']],
    ['unmark_thread_spam', ['Marking an email as not spam', 'Marked an email as not spam']],
  ])],
  ['google_calendar', new Map([
    ['list_events', ['Checking your calendar', 'Checked your calendar']],
    ['search_events', ['Searching your calendar for', 'Searched your calendar for', 'query']],
    ['get_event', ['Reading an event', 'Read an event']],
    ['create_event', ['Adding an event:', 'Added an event:', 'summary']],
    ['update_event', ['Updating an event:', 'Updated an event:', 'summary']],
    ['delete_event', ['Deleting an event', 'Deleted an event']],
    ['respond_to_event', ['Replying to an invite', 'Replied to an invite']],
    ['suggest_time', ['Finding a free time', 'Found a free time']],
    ['list_calendars', ['Checking your calendars', 'Checked your calendars']],
  ])],
  ['google_drive', new Map([
    ['search_files', ['Searching Drive for', 'Searched Drive for', 'query']],
    ['list_recent_files', ['Checking recent files', 'Checked recent files']],
    ['read_file_content', ['Reading a Drive file', 'Read a Drive file']],
    ['download_file_content', ['Reading a Drive file', 'Read a Drive file']],
    ['get_file_metadata', ['Checking a Drive file', 'Checked a Drive file']],
    ['get_file_permissions', ['Checking who can see a file', 'Checked who can see a file']],
    ['create_file', ['Creating a Drive file:', 'Created a Drive file:', 'title']],
    ['copy_file', ['Copying a Drive file', 'Copied a Drive file']],
    ['update_file', ['Updating a Drive file', 'Updated a Drive file']],
    ['upload_file_revision', ['Updating a Drive file', 'Updated a Drive file']],
    ['share_file', ['Sharing a Drive file', 'Shared a Drive file']],
    ['trash_file', ['Moving a Drive file to the bin', 'Moved a Drive file to the bin']],
    ['add_comment_reply', ['Replying to a comment', 'Replied to a comment']],
    ['resolve_comment_thread', ['Resolving a comment', 'Resolved a comment']],
    ['list_file_revisions', ['Checking file history', 'Checked file history']],
    ['request_access', ['Requesting access', 'Requested access']],
    ['list_shared_drives', ['Checking shared drives', 'Checked shared drives']],
    ['get_shared_drive_metadata', ['Checking a shared drive', 'Checked a shared drive']],
  ])],
])

function connectorCallLabel(tool) {
  const parsed = connectorTool(tool?.tool)
  if (!parsed) return null
  const running = tool?.status === 'running'
  // "Gmail: send message", the operation's own name, for any other service.
  const words = parsed.tool.replace(/[_-]+/g, ' ').trim().toLowerCase()
  const operation = `${connectorServiceName(parsed.service)}: ${words}`
  // A refused or failed call never claims its outcome ("Sent an email").
  if (callFailed(tool)) return `${operation} failed`
  if (parsed.tool === 'tool_instructions') {
    return `${running ? 'Reading' : 'Read'} ${connectorServiceName(parsed.service)} tool instructions`
  }
  // Nor does an empty one, which may only have read the tool's instructions. A
  // listing takes no input to do its work.
  if (!running && sentEmpty(tool?.input) && !parsed.tool.startsWith('list_')) return operation
  const call = CONNECTOR_CALLS.get(parsed.service)?.get(parsed.tool)
  if (call) return withDetail(running ? call[0] : call[1], summaryValue(tool?.input, call[2]))
  return operation
}

export function toolCallLabel(tool) {
  const name = effectiveToolName(tool) || 'Tool'
  // A memory lookup says what it FOUND, not what it ran: the raw command is
  // implementation vocabulary, and the count is the fact worth reading at a
  // glance. "Nothing relevant" is stated explicitly, because a silent recall
  // is indistinguishable from never having looked.
  if (name === 'AppActivity') return appActivityLabel(tool)
  if (name === 'MemoryRecall') return memoryRecallLabel(tool)
  if (name === 'PeerMessage') return peerMessageLabel(tool)
  const ownerInput = ownerInputLabel(tool)
  if (ownerInput) return ownerInput
  const connectorCall = connectorCallLabel(tool)
  if (connectorCall) return connectorCall
  const controlCall = controlCallLabel(tool)
  if (controlCall) return controlCall
  if (CATEGORY_ONLY.has(name)) {
    return tool?.status === 'running'
      ? toolActivitySingular(toolActivityLabel(name))
      : toolActivityPastSingular(toolActivityPastLabel(name) || name)
  }
  if (name === 'Skill') {
    const skills = Array.isArray(tool?.skills)
      ? tool.skills.filter(skill => typeof skill === 'string' && skill.trim())
      : (typeof tool?.skill === 'string' && tool.skill.trim() ? [tool.skill.trim()] : [])
    if (skills.length === 1) {
      return `${tool?.status === 'running' ? 'Reading' : 'Read'} the ${skills[0]} skill`
    }
    if (skills.length > 1) {
      return `${tool?.status === 'running' ? 'Reading' : 'Read'} ${skills.length} skills`
    }
  }
  let input = typeof tool?.input === 'string' ? tool.input.trim() : ''
  // The disclosed step keeps the exact path: two files can share a name, and
  // ToolBlock shows no separate input for an image. The overview line
  // (ViewedImages) names files only.
  if (name === 'ViewImage') input = imagePathFromInput(tool?.input) || input
  if (name === 'HelperSpawn' || name === 'HelperMessage' || name === 'HelperStop') input = helperDetail(input)
  const verbs = INSTANCE_VERBS.get(name)
  if (!verbs) return name + (input ? `: ${input}` : '')

  // A command still running in the background reads as running, not "Ran".
  const running = tool?.status === 'running' || !!runningBackgroundTask(tool)
  const verb = running ? verbs[0] : verbs[1]
  if (input) return `${verb} ${input}`

  const category = running
    ? toolActivitySingular(toolActivityLabel(name))
    : toolActivityPastSingular(toolActivityPastLabel(name) || name)
  return category
}

// The activity-relevant tool name for a tool block: a Read of an image file is
// an image VIEW ("Viewed an image" + picture glyph), not a file read. Claude
// surfaces both as the Read tool, so the only signal is the path's extension;
// a real ViewImage (Codex, once wired) passes straight through. Everything
// else returns the raw tool name unchanged. Takes the whole tool object
// because the classification needs its input, not just the name.
const IMAGE_PATH_RE = /\.(png|jpe?g|gif|webp|bmp|avif)(?:[?#].*)?$/i
const IMAGE_TOOL_NAMES = new Set([
  'ViewImage',
  'view_image',
  'functions:view_image',
  'functions.view_image',
])
export function effectiveToolName(tool) {
  const name = tool?.tool
  if (tool?.app_activity && typeof tool.app_activity === 'object') {
    return 'AppActivity'
  }
  // A Memory lookup is a Bash call the backend already identified from its
  // command (memory_recall.py, stamped on the one publish() funnel). Keying off
  // that stamp rather than re-matching the command here means one detection
  // point for both runners, and it keeps working after transcript compaction
  // strips the command string from a settled activity block.
  if (tool?.recall && typeof tool.recall === 'object') return 'MemoryRecall'
  // Classify as a peer card ONLY when the marker projects to a real model;
  // a malformed or future-version marker falls through to the generic tool
  // block instead of selecting a card that would render nothing.
  if (tool?.peer_message && typeof tool.peer_message === 'object'
      && peerMessageCardModel(tool.peer_message)) return 'PeerMessage'
  if (Array.isArray(tool?.skills) && tool.skills.length > 0) return 'Skill'
  if (IMAGE_TOOL_NAMES.has(name)) return 'ViewImage'
  // A nonzero exit is the only failure signal a step carries (see
  // toolBlockFailed); a failed generation must not read "Generated".
  if (name === 'ImageGen' && Number.isInteger(tool?.output_exit_code)
      && tool.output_exit_code !== 0) return 'ImageGenFailed'
  const control = controlToolName(controlForm(unwrapAppTool(tool))?.tool)
  if (control) return control
  const connector = connectorTool(name)
  if (connector) return `${CONNECTOR_KEY}${connector.service}`
  if (name === 'Read') {
    // On the wire tool.input is the STRING summary the backend builds
    // (summarize_tool_input -> the bare file_path for a Read), never the raw
    // object -- see the useStreamConnection tool-item contract. Read the path
    // from the string; keep the object shape as a defensive fallback so unit
    // fixtures and any future object-shaped source still classify.
    const path = imagePathFromInput(tool?.input)
    if (typeof path === 'string' && IMAGE_PATH_RE.test(path)) return 'ViewImage'
  }
  return name
}

// DISTINCTIVE activities break out of the mundane fold and stand as their own
// activity line, rather than collapsing into the combined "Edited files, read
// files, ran commands" summary (owner ref 2026-07-17). The read/grep/edit/bash
// plumbing is the agent's background housekeeping — one calm folded line is
// right — but a notable beat like viewing an image is worth seeing on its own,
// so scanning the transcript tells the story. Skill reads are housekeeping too:
// effectiveToolName still gives them an honest label and expandable details,
// while the ordinary activity stretch folds them beside reads and commands.
const DISTINCTIVE_ACTIVITIES = new Set([
  'ViewImage', 'ImageGen', 'ImageGenFailed', 'MemoryRecall', 'AppActivity',
])

// The one-line story of a peer-network exchange: who the agent messaged or
// heard from, and what kind of note it was. Provider-neutral — the same card
// renders whether a Claude or Codex agent sits on either end. A name the
// backend already resolved (recipient/sender) beats the raw chat id.
const PEER_KIND_VERB = new Map([
  ['request', 'a request'],
  ['handoff', 'a handoff'],
  ['finding', 'a finding'],
  ['blocker', 'a blocker'],
  ['note', 'a note'],
])

function peerKindPhrase(kind) {
  return PEER_KIND_VERB.get(kind) || 'a note'
}

function peerNamesPhrase(peers, total = null) {
  const names = Array.isArray(peers) ? peers.filter(Boolean) : []
  const count = Number.isInteger(total) && total >= names.length
    ? total
    : names.length
  if (names.length === 0) {
    return count > 0 ? `${count} agents` : null
  }
  if (count === 1) return names[0]
  if (count === 2 && names.length >= 2) return `${names[0]} and ${names[1]}`
  const others = Math.max(1, count - 1)
  return `${names[0]} and ${others} ${others === 1 ? 'other' : 'others'}`
}

export function peerMessageLabel(tool) {
  const pm = tool?.peer_message
  const running = tool?.status === 'running'
  if (!pm || typeof pm !== 'object') {
    return running ? 'Coordinating with agents' : 'Coordinated with agents'
  }
  if (pm.status === 'sending' || pm.status === 'reading') {
    // Liveness follows the TOOL, never the provisional marker: an interrupted
    // call leaves the marker unsettled, but the tool is no longer running, so
    // a historical block must not claim to be in progress.
    if (!running) return 'Agent message interrupted'
    return pm.status === 'sending' ? 'Messaging an agent' : 'Checking agent messages'
  }
  if (running && pm.direction === 'send') return 'Messaging an agent'
  if (running && pm.direction === 'read') return 'Checking agent messages'
  if (pm.status === 'sent') {
    const who = pm.broadcast ? 'the team' : peerNamesPhrase(pm.peers, pm.count)
    return who
      ? `Sent ${who} ${peerKindPhrase(pm.kind)}`
      : `Sent ${peerKindPhrase(pm.kind)}`
  }
  if (pm.status === 'received') {
    const notes = Array.isArray(pm.notes) ? pm.notes : []
    const count = typeof pm.count === 'number' ? pm.count : notes.length
    if (count === 1 && notes.length === 1 && notes[0]?.sender) {
      return `${notes[0].sender} sent ${peerKindPhrase(notes[0]?.kind)}`
    }
    return `Received ${count} agent message${count === 1 ? '' : 's'}`
  }
  if (pm.status === 'empty') return 'Checked agent messages — none new'
  if (pm.status === 'failed') return 'Agent message failed'
  return running ? 'Coordinating with agents' : 'Coordinated with agents'
}

// The one-line story of a memory lookup, including honest operational failure.
// Reading the count from the result set the backend already parsed keeps the
// activity label and the Memory card from ever disagreeing.
export function memoryRecallLabel(tool) {
  const recall = tool?.recall
  if (recall?.status === 'searching' || tool?.status === 'running') {
    return 'Searching Memory'
  }
  if (typeof recall?.display?.label === 'string' && recall.display.label.trim()) {
    return recall.display.label.trim().slice(0, 160)
  }
  if (recall?.status === 'empty') return 'Searched Memory — nothing relevant'
  if (recall?.status === 'failed') return 'Memory lookup failed'
  const count = Array.isArray(recall?.notes) ? recall.notes.length : 0
  if (count === 0) return 'Recalled from Memory'
  return `Recalled ${count} note${count === 1 ? '' : 's'} from Memory`
}

/** An image view that stands as its own line: back-to-back ones share one
 * "Viewed 3 images" line with a thumbnail strip (ViewedImages). */
export function isViewedImageTool(item) {
  return isDistinctiveActivityTool(item) && effectiveToolName(item) === 'ViewImage'
}

export function isDistinctiveActivityTool(item) {
  return item?.type === 'tool' && !isRoutineTool(item)
    && DISTINCTIVE_ACTIVITIES.has(effectiveToolName(item))
}

// A tool's owner declares routine bookkeeping (the platform for its controls,
// an app with `tools[].routine` in its manifest); the backend stamps `routine`
// on each call. Such a call never stands as its own beat or names an activity
// line beside other work. A failed, warned or receipt-less call reads like any
// other tool.
export function isRoutineTool(item) {
  if (item?.type !== 'tool' || item.routine !== true || item.status === 'failed') return false
  const activity = item.app_activity
  return !toolBlockFailed(item) && activity?.status !== 'failed'
    && !activity?.warning && !activity?.receipt_missing
}
