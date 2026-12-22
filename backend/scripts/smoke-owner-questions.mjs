/**
 * Live smoke test of the owner-question block on the served Möbius, recorded
 * frame by frame in a real browser.
 *
 * It creates its OWN scratch chat ("QA smoke: owner questions (deletes
 * itself)"), drives it through seven situations, records the block's geometry
 * on every animation frame, and deletes the chat at the end, also on failure.
 * It reads and acts on that chat only (the shell around it loads its usual
 * drawer list; nothing in it is read or touched).
 *
 * Run (from the platform checkout, as a TOP-LEVEL agent, i.e. not a helper):
 *   npm run smoke:owner-questions -- --out <dir>
 *   node backend/scripts/smoke-owner-questions.mjs --out <dir> [options]
 *   node backend/scripts/smoke-owner-questions.mjs --self-test
 *
 * Options:
 *   --out <dir>         Where frames.json, summary.txt and screenshots go (required)
 *   --width <px>        Viewport width (default 412, a phone)
 *   --height <px>       Viewport height (default 915)
 *   --provider <id>     Scratch chat provider (default claude)
 *   --model <id>        Scratch chat model (default claude-haiku-4-5-20251001;
 *                       "" keeps the owner's default for new chats)
 *   --turn-timeout <s>  Time-box for each agent turn (default 150)
 *   --self-test         Check the frame analyser on synthetic frames; no browser
 *
 * Environment: API_BASE_URL (default http://localhost:8000), AGENT_TOKEN
 * (required, never printed), CHROME_PATH (optional; default the agent
 * browser's Chrome, else Playwright's own).
 *
 * The token must not be a delegated helper's: a helper's bearer cannot send an
 * ordinary message, press Stop or delete a chat, so the script refuses it
 * before creating anything. "Not now" is an owner-only control (an agent
 * token is refused with 403); that situation reports SKIP under an agent token.
 *
 * Situations (OWNER_INPUT_REQUESTS_DESIGN.md: a partial Submit folds the
 * unanswered entries into a quiet trace line in the press frame, and
 * "Not now" only clears attention):
 *   1 turn-end show   questions appear at the end of the asking reply
 *   2 partial submit  unanswered entries fold in the press frame; the answered
 *                     entry greys in place; nothing moves before reply text
 *   3 record swap     the saved record replaces the live answered block in place
 *   4 reopen          the still-open question comes back at the end at turn end
 *   5 not now         mute keeps the block where it is, only the attention changes
 *   6 stop            a stopped turn shows the open question at the stopped reply
 *   7 reword          a reworded question comes back in its new wording, and
 *                     the draft the owner left for the old one reads "Updated"
 *                     (the tag marks a draft for an older revision; a
 *                     question with no draft shows no tag)
 * Each prints PASS, FLAG (with the frames) or SKIP (with the reason). A flash
 * is an element gone for 1-3 frames and back (or present for 1-3 frames
 * only); a jump is a document-position change outside the allowed moves. Any
 * frame where the chat itself is scrolled sideways is flagged.
 *
 * Presses on the block are made as a person makes them: the control is first
 * scrolled to the middle of the chat (as a reader would), then tapped at its
 * centre once nothing covers it. A Playwright locator click would scroll it
 * into view by itself, and for a control under the message box its retry
 * scrolls every ancestor, sideways too, inside the press's own frame, which
 * reads as the block moving.
 *
 * Pushes: an owner-question push is suppressed while a live stream subscriber
 * watches the chat (push.notify_owner_async -> presence.has_watchers). The
 * browser keeps the chat open throughout and the script also holds its own
 * stream subscription during every turn, so no push leaves the server. The
 * bell history rows a turn end still writes are dismissed by their
 * deterministic ids (owner_input.notify_owner_requests), and so is the
 * deleted-chat receipt.
 */

import process from 'node:process'
import { createHash, randomUUID } from 'node:crypto'
import { existsSync, readdirSync, readFileSync } from 'node:fs'
import { mkdir, writeFile } from 'node:fs/promises'
import path from 'node:path'

const HELP = readFileSync(new URL(import.meta.url), 'utf8')
  .split('*/')[0].replace(/^\/\*\*?/, '').replace(/^ \* ?/gm, '')

// ---------------------------------------------------------------- arguments

function parseArgs(argv) {
  const o = { out: '', width: 412, height: 915, provider: 'claude', model: 'claude-haiku-4-5-20251001', turnTimeout: 150, selfTest: false }
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i], v = () => { if (i + 1 >= argv.length) throw Error(`${a} needs a value`); return argv[++i] }
    if (a === '--help') { process.stdout.write(HELP); process.exit(0) }
    else if (a === '--out') o.out = v()
    else if (a === '--width') o.width = Number(v())
    else if (a === '--height') o.height = Number(v())
    else if (a === '--provider') o.provider = v()
    else if (a === '--model') o.model = v()
    else if (a === '--turn-timeout') o.turnTimeout = Number(v())
    else if (a === '--self-test') o.selfTest = true
    else throw Error(`unknown option ${a}`)
  }
  return o
}

// ---------------------------------------------------------------- analysis (pure)

const FLASH_MAX = 3 // frames
const MOVE_TOL = 1.5 // px

/** Runs of `false` of 1..FLASH_MAX frames between `true` (flash), and runs of
 * `true` of 1..FLASH_MAX frames between `false` (blip). */
export function flashes(series) {
  const out = []
  let i = 0
  while (i < series.length) {
    let j = i
    while (j < series.length && series[j] === series[i]) j++
    const len = j - i
    if (i > 0 && j < series.length && len <= FLASH_MAX) out.push({ kind: series[i] ? 'blip' : 'flash', from: i, frames: len })
    i = j
  }
  return out
}

/** Consecutive-frame position changes above the tolerance. */
export function jumps(values) {
  const out = []
  for (let i = 1; i < values.length; i++) {
    const a = values[i - 1], b = values[i]
    if (a == null || b == null) continue
    if (Math.abs(b - a) > MOVE_TOL) out.push({ frame: i, from: a, to: b })
  }
  return out
}

const liveBlock = f => f.blocks.find(b => b.kind === 'live')
const recordBlocks = f => f.blocks.filter(b => b.kind === 'record')
const entryIn = (block, id) => block?.entries.find(e => e.id === id && e.height > 0)
const entryAnywhere = (f, id) => f.blocks.map(b => entryIn(b, id)).find(Boolean)
const hasTrace = (f, needle) => f.traces.some(t => !needle || t.text.includes(needle))

/** Element flashes/blips for the block, its entries, trace lines and Thinking. */
function presenceFlags(frames, ids) {
  const flags = []
  const track = (label, pred) => {
    for (const f of flashes(frames.map(pred))) flags.push(`${label} ${f.kind} for ${f.frames} frame(s) at frame ${frames[f.from].frame}`)
  }
  track('live block', f => !!liveBlock(f))
  track('record block', f => recordBlocks(f).length > 0)
  track('trace line', f => f.traces.length > 0)
  track('Thinking', f => !!f.thinking)
  for (const id of ids) track(`entry ${id.slice(0, 8)}`, f => !!entryAnywhere(f, id))
  const sideways = frames.find(f => f.chatLeft)
  if (sideways) flags.push(`the chat is scrolled sideways by ${sideways.chatLeft} px from frame ${sideways.frame}`)
  return flags
}

/** Whether a block sits at the end: after the last reply row. */
function atEnd(f, block) {
  const last = f.replies.at(-1)
  return !last || block.docTop >= last.docBottom - MOVE_TOL
}

function settledChecks(frames, startIdx, pickBlock, label) {
  const flags = []
  const after = frames.slice(startIdx)
  const tops = after.map(f => pickBlock(f)?.docTop ?? null)
  for (const j of jumps(tops)) flags.push(`${label} jumped ${j.from}->${j.to} at frame ${after[j.frame].frame}`)
  return flags
}

/** S1/S4/S6/S7: the block (with `id`) appears at the end after `fromT` and stays put. */
export function analyseAppear(frames, { id, fromT, needTag = null, needPrompt = null, ids = [] }) {
  const flags = presenceFlags(frames.filter(f => f.t >= fromT), ids)
  const idx = frames.findIndex(f => f.t >= fromT && entryIn(liveBlock(f), id))
  if (idx < 0) return { status: 'FLAG', flags: [...flags, `entry ${id.slice(0, 8)} never appeared in a live block`] }
  const f = frames[idx], block = liveBlock(f)
  if (!atEnd(f, block)) flags.push(`block appeared at doc ${block.docTop}, above the last reply's end ${f.replies.at(-1)?.docBottom} (frame ${f.frame})`)
  if (needTag) {
    const tagged = frames.slice(idx).some(x => entryIn(liveBlock(x), id)?.tag === needTag)
    if (!tagged) flags.push(`entry never showed "${needTag}"`)
  }
  if (needPrompt) {
    const worded = frames.slice(idx).some(x => entryIn(liveBlock(x), id)?.prompt?.includes(needPrompt))
    if (!worded) flags.push(`entry never showed the wording "${needPrompt}"`)
  }
  flags.push(...settledChecks(frames, idx, liveBlock, 'live block'))
  return { status: flags.length ? 'FLAG' : 'PASS', flags, appearedAt: f.frame, appearedT: f.t }
}

/** Whether the view's scroll changed between two frames only because the
 * document got shorter under a view near its bottom (the fold clamps it). */
function clamped(a, b) {
  return b.scroll && a.scroll && b.scroll.top < a.scroll.top
    && Math.abs(b.scroll.top - (b.scroll.height - b.scroll.client)) <= MOVE_TOL
}

/** S2: the fold happens in the press frame and nothing moves until reply text,
 * except the one clamp of a view held near the bottom in the fold frame (the
 * block shrinks there, so a view within that much of the bottom follows it). */
export function analyseSubmit(frames, { pressT, answered, unanswered, ids = [] }) {
  const flags = presenceFlags(frames, ids)
  const before = frames.filter(f => f.t < pressT).at(-1)
  const pi = frames.findIndex(f => f.t >= pressT)
  if (!before || pi < 0) return { status: 'SKIP', flags: ['no frames around the press'] }
  // Old-layout frames: the unanswered entry still drawn after the press.
  let stale = 0
  for (let i = pi; i < frames.length && entryAnywhere(frames[i], unanswered); i++) stale++
  if (stale) flags.push(`unanswered entry still drawn ${stale} frame(s) after the press (frames ${frames[pi].frame}..${frames[pi + stale - 1].frame})`)
  const press = frames[pi + stale] || frames[pi]
  if (!hasTrace(press)) flags.push(`no trace line in the fold frame ${press.frame}`)
  // Nothing on screen moves from the press until the first new reply text.
  const replyCount = before.replies.length
  const textIdx = frames.findIndex((f, i) => i >= pi && f.replies.length > replyCount && f.replies.at(-1).text > 0)
  const end = textIdx < 0 ? frames.length : textIdx
  let vTop0 = entryAnywhere(before, answered)?.top
  let clamp = null
  for (let i = pi; i < end; i++) {
    const e = entryAnywhere(frames[i], answered)
    if (!e) { flags.push(`answered entry missing at frame ${frames[i].frame}`); break }
    if (Math.abs(e.top - vTop0) <= MOVE_TOL) continue
    const prev = frames[i - 1]
    const byScroll = prev?.scroll && frames[i].scroll
      && Math.abs((e.top - vTop0) + (frames[i].scroll.top - prev.scroll.top)) <= MOVE_TOL
    if (i === pi + stale && clamp == null && byScroll && clamped(prev, frames[i])) {
      clamp = `the fold clamped a view near the bottom by ${Math.round(prev.scroll.top - frames[i].scroll.top)} px at frame ${frames[i].frame}`
      vTop0 = e.top
      continue
    }
    flags.push(`answered entry moved on screen ${vTop0}->${e.top} at frame ${frames[i].frame} (before reply text)`); break
  }
  // Its document position stays constant until the record swap (S3 checks the swap itself).
  const dTop0 = entryAnywhere(before, answered)?.docTop
  for (let i = pi; i < frames.length; i++) {
    const e = entryIn(liveBlock(frames[i]), answered)
    if (!e) break
    if (Math.abs(e.docTop - dTop0) > MOVE_TOL) { flags.push(`answered entry moved in the document ${dTop0}->${e.docTop} at frame ${frames[i].frame}`); break }
  }
  const greyed = frames.slice(pi, pi + 3).map(f => entryAnywhere(f, answered)?.state).filter(Boolean)
  return { status: flags.length ? 'FLAG' : 'PASS', flags, staleFrames: stale, answeredStates: [...new Set(greyed)], replyTextFrame: textIdx < 0 ? null : frames[textIdx].frame, ...(clamp ? { note: clamp } : {}) }
}

/** S3: the saved record replaces the live answered entry without movement or a gap. */
export function analyseSwap(frames, { pressT, answered }) {
  const flags = []
  const si = frames.findIndex(f => f.t >= pressT && recordBlocks(f).some(b => entryIn(b, answered)))
  if (si < 0) return { status: 'SKIP', flags: ['the saved record never appeared in the window'] }
  const prev = frames.slice(0, si).reverse().find(f => entryAnywhere(f, answered))
  const gap = si - frames.indexOf(prev) - 1
  if (gap > 0) flags.push(`answered entry absent for ${gap} frame(s) before the record (flash) at frame ${frames[si].frame}`)
  const rec = recordBlocks(frames[si]).map(b => entryIn(b, answered)).find(Boolean)
  const old = entryAnywhere(prev, answered)
  if (old && Math.abs(rec.docTop - old.docTop) > MOVE_TOL) flags.push(`record entry at doc ${rec.docTop}, live entry was at ${old.docTop} (frame ${frames[si].frame})`)
  if (old && Math.abs(rec.top - old.top) > MOVE_TOL && Math.abs(frames[si].scroll.top - prev.scroll.top) < MOVE_TOL) flags.push(`record entry on screen ${old.top}->${rec.top} without scrolling`)
  for (const f of flashes(frames.slice(si).map(x => recordBlocks(x).some(b => entryIn(b, answered))))) flags.push(`record ${f.kind} ${f.frames} frame(s) after the swap`)
  return { status: flags.length ? 'FLAG' : 'PASS', flags, swapFrame: frames[si].frame }
}

/** S5: "Not now" keeps the block present and still; only its attention changes. */
export function analyseMute(frames, { pressT, id }) {
  const flags = []
  const pi = frames.findIndex(f => f.t >= pressT)
  if (pi < 0) return { status: 'SKIP', flags: ['no frames after the press'] }
  const base = entryIn(liveBlock(frames[Math.max(0, pi - 1)]), id)
  for (let i = pi; i < frames.length; i++) {
    const e = entryIn(liveBlock(frames[i]), id)
    if (!e) { flags.push(`entry gone at frame ${frames[i].frame}`); break }
    if (base && Math.abs(e.docTop - base.docTop) > MOVE_TOL) { flags.push(`entry moved ${base.docTop}->${e.docTop} at frame ${frames[i].frame}`); break }
  }
  const muted = frames.slice(pi).some(f => liveBlock(f)?.muted)
  if (!muted) flags.push('the control never turned into Undo (not muted)')
  return { status: flags.length ? 'FLAG' : 'PASS', flags }
}

/** While a turn runs, the open question is not drawn (except a pinned block). */
export function hiddenWhileRunning(frames, { fromT, toT, id }) {
  const shown = frames.filter(f => f.t > fromT && f.t < toT && entryIn(liveBlock(f), id) && f.stop)
  return shown.length ? [`open question drawn during the run in ${shown.length} frame(s), first ${shown[0].frame}`] : []
}

// ---------------------------------------------------------------- self-test

/** The live run cannot run in the self-test (it needs a top-level token and
 * the served app), so its one known trap is checked on the source: a helper
 * declared at the top of `live()` and declared again in a block inside it
 * shadows the helper for that whole block, and a call there before the inner
 * declaration throws. */
export function shadowedLiveHelpers(source) {
  const body = source.slice(source.search(/^async function live\(/m), source.search(/^const opts = parseArgs/m))
  const top = new Set([...body.matchAll(/^  (?:const|let) (\w+)\b/gm)].map(m => m[1]))
  const lines = body.split('\n')
  return lines.flatMap((line, i) => {
    const m = line.match(/^ {4,}(?:const|let) (\w+)\b/)
    return m && top.has(m[1]) ? [`${m[1]} redeclared in a block (line ${i + 1} of live())`] : []
  })
}

function selfTest() {
  const assert = (c, m) => { if (!c) { console.error('SELF-TEST FAIL:', m); process.exit(1) } }
  assert(JSON.stringify(flashes([true, true, false, true, true])) === JSON.stringify([{ kind: 'flash', from: 2, frames: 1 }]), 'one-frame flash')
  assert(flashes([false, true, true, false]).length === 1 && flashes([false, true, true, false])[0].kind === 'blip', 'two-frame blip')
  assert(flashes([true, false, false, false, false, true]).length === 0, 'a long gap is not a flash')
  assert(jumps([10, 10, 10.5, 30]).length === 1, 'jump over tolerance')
  const mk = (frame, t, o = {}) => ({ frame, t, scroll: { top: 0 }, replies: o.replies || [{ docBottom: 100, text: 5 }], traces: o.traces || [], thinking: null, stop: false, blocks: o.blocks || [] })
  const e = (id, top, state = 'open') => ({ id, top, docTop: top, height: 40, state })
  const live = (...entries) => ({ kind: 'live', docTop: 110, entries })
  const fr = [mk(0, 0, { blocks: [live(e('a', 120), e('b', 170))] }), mk(1, 16, { blocks: [live(e('a', 120), e('b', 170))] }), mk(2, 33, { blocks: [live(e('a', 120, 'sent'))], traces: [{ text: 'b' }] })]
  assert(analyseSubmit(fr, { pressT: 20, answered: 'a', unanswered: 'b' }).status === 'PASS', 'clean fold passes')
  const stale = [fr[0], fr[1], { ...fr[1], frame: 2, t: 33 }, { ...fr[2], frame: 3, t: 50 }]
  const r = analyseSubmit(stale, { pressT: 10, answered: 'a', unanswered: 'b' })
  assert(r.status === 'FLAG' && r.staleFrames === 2, 'old-layout frames flagged')
  // A fold under a view near the bottom clamps the scroll once: noted, not flagged.
  const sc = (top, height) => ({ top, height, client: 800 })
  const cl = [{ ...fr[0], scroll: sc(150, 1000) }, { ...fr[1], scroll: sc(150, 1000) },
    { ...fr[2], scroll: sc(100, 900), blocks: [live({ ...e('a', 170, 'sent'), docTop: 120 })] }]
  const rc = analyseSubmit(cl, { pressT: 20, answered: 'a', unanswered: 'b' })
  assert(rc.status === 'PASS' && rc.note, 'a fold-frame clamp is noted, not flagged')
  const nc = [cl[0], cl[1], { ...cl[2], scroll: sc(100, 1000) }]
  assert(analyseSubmit(nc, { pressT: 20, answered: 'a', unanswered: 'b' }).status === 'FLAG', 'a scroll that is no clamp is flagged')
  assert(analyseSubmit([fr[0], fr[1], { ...fr[2], chatLeft: 32 }], { pressT: 20, answered: 'a', unanswered: 'b' }).status === 'FLAG', 'a sideways chat is flagged')
  const sw = [fr[2], mk(3, 50, { blocks: [{ kind: 'record', docTop: 110, entries: [e('a', 120, 'sent')] }] })]
  assert(analyseSwap(sw, { pressT: 0, answered: 'a' }).status === 'PASS', 'clean swap passes')
  const swGap = [fr[2], mk(3, 50), mk(4, 66, { blocks: [{ kind: 'record', docTop: 110, entries: [e('a', 124, 'sent')] }] })]
  assert(analyseSwap(swGap, { pressT: 0, answered: 'a' }).flags.length >= 2, 'gap and move flagged')
  const ap = [mk(0, 0), mk(1, 16, { blocks: [live(e('b', 120))] }), mk(2, 33, { blocks: [live(e('b', 120))] })]
  assert(analyseAppear(ap, { id: 'b', fromT: 0 }).status === 'PASS', 'appear at end passes')
  const apMid = [mk(0, 0), mk(1, 16, { blocks: [{ kind: 'live', docTop: 50, entries: [e('b', 60)] }] })]
  assert(analyseAppear(apMid, { id: 'b', fromT: 0 }).status === 'FLAG', 'appear mid-transcript flagged')
  const shadowed = shadowedLiveHelpers(readFileSync(new URL(import.meta.url), 'utf8'))
  assert(!shadowed.length, `live() shadows its own helpers: ${shadowed.join('; ')}`)
  assert(shadowedLiveHelpers('async function live() {\n  const press = 1\n  if (x) {\n    const press = 2\n  }\n}\nconst opts = parseArgs()').length === 1, 'the shadow check finds a redeclared helper')
  console.log('self-test ok')
}

// ---------------------------------------------------------------- in-page recorder

/* Installed into the page; samples on every animation frame while recording. */
function installRecorder() {
  const ids = new WeakMap(); let next = 1
  const idOf = el => { if (!ids.has(el)) ids.set(el, next++); return ids.get(el) }
  const r2 = n => Math.round(n * 100) / 100
  let records = [], on = false, frame = 0
  const view = () => document.querySelector('.shell__view--active') || document
  const scroller = () => [...view().querySelectorAll('.chat__scroll')].find(e => e.clientHeight > 0)
  function sample(t) {
    if (!on) return
    const s = scroller(); const sTop = s ? s.getBoundingClientRect().top : 0; const st = s ? s.scrollTop : 0
    const geo = el => { const b = el.getBoundingClientRect(); return { el: idOf(el), top: r2(b.top), height: r2(b.height), docTop: r2(b.top - sTop + st), docBottom: r2(b.bottom - sTop + st) } }
    const blocks = [...view().querySelectorAll('section.qcard.owner-requests')].map(el => ({
      kind: el.classList.contains('owner-requests--record') ? 'record' : 'live', ...geo(el),
      muted: !!el.querySelector('.owner-requests__mute--undo'),
      entries: [...el.querySelectorAll('.owner-requests__entry[data-request-id]')].map(en => ({
        id: en.dataset.requestId, state: en.dataset.state || '', ...geo(en),
        tag: en.querySelector('.owner-requests__tag')?.textContent || '',
        prompt: (en.querySelector('.qcard__text')?.textContent || '').slice(0, 80),
      })),
    }))
    const traces = [...view().querySelectorAll('.owner-requests-row--aside')].map(el => ({ ...geo(el), text: (el.textContent || '').slice(0, 120) }))
    const replies = s ? [...s.querySelectorAll('li.chat__msg--assistant:not(.owner-requests-row)')].slice(-4).map(el => ({ ...geo(el), text: (el.textContent || '').trim().length })) : []
    const th = view().querySelector('.chat__thinking')
    const chat = s?.closest('.chat')
    records.push({ frame: frame++, t: r2(t), scroll: s ? { top: r2(st), height: s.scrollHeight, client: s.clientHeight } : null,
      chatLeft: (chat?.scrollLeft || 0) + (s?.scrollLeft || 0),
      blocks, traces, replies, thinking: th ? geo(th) : null, stop: !!view().querySelector('.chat__stop'),
      meta: [...view().querySelectorAll('.chat__msg-meta--visible')].slice(-1).map(geo)[0] || null })
    requestAnimationFrame(sample)
  }
  // Presses are stamped at pointerdown, before any handler, so a "press frame"
  // is exactly the first sample after the press.
  document.addEventListener('pointerdown', e => {
    const hit = e.target.closest?.('.qcard__submit, .owner-requests__mute, .chat__stop')
    if (hit && on) window.__smokePresses.push({ what: hit.className, t: performance.now(), frame })
  }, true)
  window.__smokePresses = []
  window.__smokeStart = () => { records = []; frame = 0; window.__smokePresses = []; on = true; requestAnimationFrame(sample) }
  window.__smokeStop = () => { on = false; return { frames: records, presses: window.__smokePresses } }
  window.__smokeNow = () => performance.now()
}

// ---------------------------------------------------------------- live run

function claims(token) {
  try { return JSON.parse(Buffer.from(token.split('.')[1], 'base64url').toString()) } catch { return {} }
}

function uuid5(name) {
  const ns = Buffer.from('6ba7b8119dad11d180b400c04fd430c8', 'hex') // NAMESPACE_URL
  const h = createHash('sha1').update(Buffer.concat([ns, Buffer.from(name)])).digest()
  h[6] = (h[6] & 0x0f) | 0x50; h[8] = (h[8] & 0x3f) | 0x80
  const x = h.subarray(0, 16).toString('hex')
  return `${x.slice(0, 8)}-${x.slice(8, 12)}-${x.slice(12, 16)}-${x.slice(16, 20)}-${x.slice(20)}`
}

function chromePath() {
  if (process.env.CHROME_PATH) return process.env.CHROME_PATH
  const root = '/opt/agent-browser/browsers'
  const dir = existsSync(root) && readdirSync(root).filter(d => d.startsWith('chrome-')).sort().at(-1)
  return dir && existsSync(path.join(root, dir, 'chrome')) ? path.join(root, dir, 'chrome') : undefined
}

const sleep = ms => new Promise(r => setTimeout(r, ms))

async function live(o) {
  const token = process.env.AGENT_TOKEN
  if (!token) throw Error('AGENT_TOKEN is required')
  if (claims(token).delegation_id) {
    console.error('REFUSED: this is a delegated helper token. A helper cannot send an ordinary message, press Stop or delete a chat,\nso the scratch chat could not be driven or removed. Run this from a top-level chat. Nothing was created.')
    process.exit(2)
  }
  if (!o.out) throw Error('--out <dir> is required')
  const { chromium } = await import('@playwright/test')
  const base = (process.env.API_BASE_URL || 'http://localhost:8000').replace(/\/api\/?$/, '').replace(/\/$/, '')
  await mkdir(o.out, { recursive: true })
  const api = async (method, p, body) => {
    const res = await fetch(base + p, { method, headers: { Authorization: `Bearer ${token}`, ...(body ? { 'Content-Type': 'application/json' } : {}) }, body: body ? JSON.stringify(body) : undefined })
    const text = await res.text(); let json = null; try { json = JSON.parse(text) } catch {}
    return { status: res.status, json, text: text.slice(0, 300), headers: res.headers }
  }

  const results = {}, windows = {}, seenRequests = new Set()
  let chatId = null, browser = null, watching = false, recoveryNote = null
  const log = m => console.log(`[${new Date().toISOString().slice(11, 19)}] ${m}`)
  const runtime = async () => {
    const r = await api('GET', `/api/chats/${chatId}/runtime`)
    for (const q of r.json?.owner_requests || []) seenRequests.add(`${q.id}@${q.revision}`)
    return r.json || {}
  }
  // Presence: hold a stream subscription whenever a turn's broadcast exists.
  const watch = async () => {
    while (watching) {
      try {
        const ctl = new AbortController(); const stopper = setInterval(() => { if (!watching) ctl.abort() }, 500)
        const res = await fetch(`${base}/api/chats/${chatId}/stream`, { headers: { Authorization: `Bearer ${token}` }, signal: ctl.signal })
        if (res.status === 200 && res.body) for await (const _ of res.body) { if (!watching) break }
        clearInterval(stopper)
      } catch {}
      await sleep(400)
    }
  }
  const waitFor = async (pred, ms, label) => {
    const end = Date.now() + ms
    while (Date.now() < end) { const v = await pred(); if (v) return v; await sleep(300) }
    throw Error(`timed out after ${Math.round(ms / 1000)} s waiting for ${label}`)
  }
  const waitTurnEnd = async () => { await waitFor(async () => (await runtime()).running, 30000, 'the turn to start').catch(() => {}); await waitFor(async () => !(await runtime()).running, o.turnTimeout * 1000, 'the turn to end') }
  const send = async content => {
    const r = await api('POST', `/api/chats/${chatId}/messages`, { content, cid: randomUUID() })
    if (r.status !== 202) throw Error(`send refused ${r.status}: ${r.text}`)
  }

  let page
  const record = async (name, fn, settleMs = 2500) => {
    await page.evaluate(() => window.__smokeStart())
    const t0 = await page.evaluate(() => window.__smokeNow())
    let extra = {}
    try { extra = (await fn(t0)) || {} } finally {
      await sleep(settleMs)
      const got = await page.evaluate(() => window.__smokeStop())
      windows[name] = { t0, ...extra, presses: got.presses, frames: got.frames }
      await page.screenshot({ path: path.join(o.out, `${name}.png`) }).catch(() => {})
    }
    return windows[name]
  }
  const nowT = () => page.evaluate(() => window.__smokeNow())
  // Press a control as a person does (see the header): scroll it to the
  // middle of the chat, let that settle into the recorded frames, then tap
  // or click its centre, refusing if something covers it there.
  const pressControl = async selector => {
    const target = page.locator(selector).first()
    await target.waitFor({ state: 'visible', timeout: 15000 })
    await target.evaluate(el => {
      const scroller = el.closest('.chat__scroll')
      if (!scroller) return
      const view = scroller.getBoundingClientRect(), box = el.getBoundingClientRect()
      scroller.scrollTop += (box.top + box.height / 2) - (view.top + view.height / 2)
    })
    await sleep(400)
    const box = await target.boundingBox()
    if (!box) throw Error(`${selector} has no box to press`)
    const x = box.x + box.width / 2, y = box.y + box.height / 2
    const hit = await page.evaluate(([px, py, sel]) => !!document.elementFromPoint(px, py)?.closest(sel), [x, y, selector])
    if (!hit) throw Error(`${selector} is covered at its centre`)
    if (o.width < 600) await page.touchscreen.tap(x, y)
    else await page.mouse.click(x, y)
  }
  const LIVE = '.shell__view--active section.qcard.owner-requests:not(.owner-requests--record)'
  const situation = async (key, fn) => {
    try { results[key] = await fn() } catch (e) { results[key] = { status: 'SKIP', flags: [String(e.message || e)] } }
    log(`${key}: ${results[key].status}`)
  }

  try {
    const create = await api('POST', '/api/chats', { title: 'QA smoke: owner questions (deletes itself)', ...(o.model ? { agent: { provider: o.provider, model: o.model } } : {}) })
    if (create.status >= 300) throw Error(`could not create the scratch chat (${create.status}): ${create.text}`)
    chatId = create.json.id || create.json.chat?.id
    log(`scratch chat ${chatId}`)
    watching = true; watch()

    browser = await chromium.launch({ headless: true, executablePath: chromePath(), args: ['--no-sandbox', '--disable-dev-shm-usage'] })
    const context = await browser.newContext({ viewport: { width: o.width, height: o.height }, hasTouch: o.width < 600, isMobile: o.width < 600, serviceWorkers: 'block' })
    await context.addInitScript(v => localStorage.setItem('token', v), token)
    await context.addInitScript(installRecorder)
    page = await context.newPage()
    const muteResponses = []
    page.on('response', r => { if (r.url().includes(`/api/chats/${chatId}/input-requests/mute`)) muteResponses.push(r.status()) })
    const stopResponses = []
    page.on('response', r => { if (r.url().endsWith('/api/chat/stop')) stopResponses.push(r.status()) })
    await page.goto(`${base}/shell/?chat=${chatId}`, { waitUntil: 'domcontentloaded' })
    await page.waitForSelector('.shell__view--active .chat__scroll', { state: 'attached', timeout: 60000 })
    await sleep(1500)

    let q1 = null, q2 = null
    // 1: questions appear at the end of the asking reply.
    await situation('1 turn-end show', async () => {
      const w = await record('s1', async () => {
        await send('This is an automated UI smoke test. Do exactly this and nothing else. Use your owner_input tool twice: '
          + 'op "add", kind "question", key "smoke-colour", prompt "Smoke: pick a colour", options [{"label":"Red"},{"label":"Blue"}]; '
          + 'then op "add", kind "question", key "smoke-size", prompt "Smoke: pick a size", options [{"label":"Small"},{"label":"Large"}]. '
          + 'Then reply with the single word "Asked." and end your turn. Whenever you later receive my answers, reply with one short sentence and do not call any tool.')
        await waitTurnEnd()
        const rt = await runtime()
        const reqs = rt.owner_requests || []
        q1 = reqs.find(q => q.key === 'smoke-colour')?.id; q2 = reqs.find(q => q.key === 'smoke-size')?.id
        if (!q1 || !q2) throw Error(`the agent did not ask both questions (open: ${reqs.map(q => q.key).join(', ') || 'none'})`)
        await page.waitForSelector(`section.qcard.owner-requests:not(.owner-requests--record) [data-request-id="${q2}"]`, { timeout: 15000 })
      })
      return analyseAppear(w.frames, { id: q2, fromT: w.t0, ids: [q1, q2] })
    })

    // 2-4: partial Submit, record swap, reopening at turn end.
    let w2 = null
    if (q1 && q2) {
      w2 = await record('s2-4', async () => {
        await pressControl(`${LIVE} [data-request-id="${q1}"] .qcard__opt-choice`)
        await sleep(400)
        await pressControl(`${LIVE} .qcard__submit`)
        await page.evaluate(() => document.activeElement?.blur())
        const runStart = await nowT()
        await waitTurnEnd().catch(e => { throw Error(`answer turn: ${e.message}`) })
        const turnEnd = await nowT()
        await page.waitForSelector(`section.qcard.owner-requests:not(.owner-requests--record) [data-request-id="${q2}"]`, { timeout: 45000 }).catch(() => {})
        return { runStart, turnEnd }
      }, 3000)
      const pressed = w2.presses.find(p => p.what.includes('qcard__submit'))
      await situation('2 partial submit', async () => pressed ? analyseSubmit(w2.frames, { pressT: pressed.t, answered: q1, unanswered: q2, ids: [q1] }) : { status: 'SKIP', flags: ['Submit press not seen'] })
      await situation('3 record swap', async () => pressed ? analyseSwap(w2.frames, { pressT: pressed.t, answered: q1 }) : { status: 'SKIP', flags: ['Submit press not seen'] })
      await situation('4 turn-end reopen', async () => {
        if (!w2.turnEnd) return { status: 'SKIP', flags: ['the answer turn did not end in time'] }
        const r = analyseAppear(w2.frames, { id: q2, fromT: w2.turnEnd - 1500 })
        r.flags.push(...hiddenWhileRunning(w2.frames, { fromT: pressed?.t ?? w2.t0, toT: w2.turnEnd - 1500, id: q2 }))
        if (r.appearedT) r.reopenedAfterMs = Math.round(r.appearedT - w2.turnEnd)
        r.status = r.flags.length ? 'FLAG' : 'PASS'
        return r
      })
    } else for (const k of ['2 partial submit', '3 record swap', '4 turn-end reopen']) results[k] = { status: 'SKIP', flags: ['situation 1 did not produce both questions'] }

    const q2Shown = async () => q2 && await page.locator(`.shell__view--active section.qcard.owner-requests:not(.owner-requests--record) [data-request-id="${q2}"]`).count() > 0
    // 5: Not now only clears attention.
    await situation('5 not now', async () => {
      if (!await q2Shown()) return { status: 'SKIP', flags: ['no open question on screen'] }
      const w = await record('s5', async () => {
        await sleep(300)
        await pressControl(`${LIVE} .owner-requests__mute`)
        await sleep(1500)
      })
      if (muteResponses.some(s => s === 403)) return { status: 'SKIP', flags: ['"Not now" is owner-only; this agent token was refused (403)'] }
      const pressed = w.presses.find(p => p.what.includes('owner-requests__mute'))
      return pressed ? analyseMute(w.frames, { pressT: pressed.t, id: q2 }) : { status: 'SKIP', flags: ['mute press not seen'] }
    })
    // Situation 7 needs a draft for the wording about to change: pick an
    // option without submitting it. The presses engaged the block; let
    // its 30-second grace run out so the next turn starts from a released block.
    let drafted = false
    if (await q2Shown()) {
      await pressControl(`${LIVE} [data-request-id="${q2}"] .qcard__opt-choice`).then(() => { drafted = true }).catch(e => log(`could not leave a draft: ${e.message}`))
      await page.evaluate(() => document.activeElement?.blur())
      await sleep(32000)
    }

    // 7: a reword shows "Updated".
    await situation('7 reword', async () => {
      if (!q2) return { status: 'SKIP', flags: ['no open question to reword'] }
      const w = await record('s7', async () => {
        await send('Automated smoke test, step 2: use your owner_input tool once with op "update", key "smoke-size", prompt "Smoke: pick a size (reworded)". Then reply with the single word "Reworded." and end your turn.')
        await waitTurnEnd()
        const end = await nowT()
        await page.waitForSelector(`[data-request-id="${q2}"] .owner-requests__tag`, { timeout: 20000 }).catch(() => {})
        return { turnEnd: end }
      })
      const rt = await runtime()
      if (!(rt.owner_requests || []).some(q => q.id === q2 && q.revision > 1)) return { status: 'SKIP', flags: ['the agent did not reword the question'] }
      // "Updated" marks a draft left for the older wording; without one, only the wording changes.
      const r = analyseAppear(w.frames, { id: q2, fromT: w.turnEnd - 1500, needTag: drafted ? 'Updated' : null, needPrompt: '(reworded)' })
      if (!drafted) r.flags.push('no draft was left before the reword, so "Updated" was not checked')
      r.flags.push(...hiddenWhileRunning(w.frames, { fromT: w.t0 + 2000, toT: w.turnEnd - 1500, id: q2 }))
      r.status = r.flags.length ? 'FLAG' : 'PASS'
      return r
    })

    // 6: Stop a running turn; the open question appears at the stopped reply.
    await situation('6 stop', async () => {
      if (!q2) return { status: 'SKIP', flags: ['no open question'] }
      const w = await record('s6', async () => {
        await send('Automated smoke test, step 3: run the shell command "sleep 120" with your Bash tool, then reply "Slept." Do not use owner_input.')
        await waitFor(async () => (await runtime()).running, 30000, 'the turn to start')
        await sleep(6000)
        await page.locator('.shell__view--active .chat__stop').first().click({ timeout: 10000 })
        await sleep(1500)
        if (stopResponses.some(s => s === 403)) throw Error('Stop was refused (403) for this token')
        await waitFor(async () => !(await runtime()).running, 60000, 'the stopped turn to end')
        const end = await nowT()
        await page.waitForSelector(`section.qcard.owner-requests:not(.owner-requests--record) [data-request-id="${q2}"]`, { timeout: 20000 }).catch(() => {})
        return { turnEnd: end }
      })
      return analyseAppear(w.frames, { id: q2, fromT: w.turnEnd - 2000 })
    })
  } finally {
    watching = false
    if (browser) await browser.close().catch(() => {})
    if (chatId) {
      await runtime().catch(() => {})
      const del = await api('DELETE', `/api/chats/${chatId}`).catch(e => ({ status: 0, text: String(e) }))
      const gone = await api('GET', `/api/chats/${chatId}`).catch(() => ({ status: 0 }))
      log(`deleted scratch chat: DELETE ${del.status}, GET after ${gone.status}`)
      // The bell rows this chat's turn ends wrote, by their deterministic ids
      // (every subset of the request revisions it showed), and the deletion receipt.
      const items = [...seenRequests].sort()
      let dismissed = 0
      for (let m = 1; m < (1 << items.length) && items.length <= 10; m++) {
        const subset = items.filter((_, i) => m & (1 << i))
        if (new Set(subset.map(s => s.split('@')[0])).size !== subset.length) continue
        const r = await api('DELETE', `/api/notifications/${uuid5(`owner-input:requests:${chatId}:${subset.join(',')}`)}`).catch(() => ({ status: 0 }))
        if (r.status === 200) dismissed++
      }
      const receipt = del.headers?.get?.('x-recovery-notification-id')
      if (receipt) { const r = await api('DELETE', `/api/notifications/${receipt}`); if (r.status === 200) dismissed++ }
      recoveryNote = `notifications dismissed: ${dismissed}`
      log(recoveryNote)
      results.cleanup = { chatId, deleteStatus: del.status, getAfterDelete: gone.status, dismissed }
    }
    const order = ['1 turn-end show', '2 partial submit', '3 record swap', '4 turn-end reopen', '5 not now', '6 stop', '7 reword']
    const lines = [`owner-question smoke ${o.width}x${o.height} chat ${chatId || '-'}`]
    for (const k of order) {
      const r = results[k] || { status: 'SKIP', flags: ['not reached'] }
      lines.push(`${r.status.padEnd(4)} ${k}${r.reopenedAfterMs != null ? ` (reopened ${r.reopenedAfterMs} ms after turn end)` : ''}${r.staleFrames != null ? ` (old-layout frames after press: ${r.staleFrames})` : ''}`)
      if (r.note) lines.push(`       note: ${r.note}`)
      for (const f of r.flags || []) lines.push(`       - ${f}`)
    }
    const summary = lines.join('\n')
    console.log(`\n${summary}`)
    await writeFile(path.join(o.out, 'summary.txt'), summary + '\n')
    await writeFile(path.join(o.out, 'frames.json'), JSON.stringify({ base, chatId, width: o.width, height: o.height, results, windows }, null, 1))
    console.log(`trace: ${path.join(o.out, 'frames.json')}`)
  }
}

const opts = parseArgs(process.argv.slice(2))
if (opts.selfTest) selfTest()
else await live(opts)
