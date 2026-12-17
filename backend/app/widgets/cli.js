#!/usr/bin/env node
/*
 * Test-run a widget spec the way a phone would, with the shared runtime.
 *
 *   node cli.js check  < spec.json     validate, render every layout, then play
 *                                       random taps on each and report problems
 *   node cli.js run    < scenario.json  {spec, state?, ctx?, steps: [{tap?, action?, ctx?}]}
 *                                       one result per step; tap is the label of a
 *                                       button ("New game") or a grid cell ("r2c5"),
 *                                       action is {name, args}. ctx carries over:
 *                                       a step's ctx changes only the fields it names.
 *
 * Time: now (epoch ms) and tzOffset (minutes east of UTC) default to the real
 * time and this machine's zone; --now=<ms> and --tz=<minutes> set them.
 * Live data: --data-file=<path> (JSON) becomes ctx.data, computed at --now.
 * check plays with that data and also draws each layout without any, as a
 * phone shows it before its first fetch or offline.
 * Each step gets its own seed (step number) unless ctx.seed is set; phones
 * and the chat preview send a fresh random seed with every call.
 *
 * Output is JSON on stdout; add --text for a readable report instead. Each
 * runtime call runs in a fresh node:vm context without host objects and is cut
 * off after LIMITS.callMillis (node:vm is a time box, not a security boundary;
 * phones run the same file in a real sandbox).
 */
'use strict'

const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')

const RUNTIME_SOURCE = fs.readFileSync(path.join(__dirname, 'runtime.js'), 'utf8')
const SIZES = ['small', 'medium', 'large']
const WALK_TAPS = 40
const WALKS = 3
// A fifth of the hosts' per-call budget (LIMITS.callMillis): headroom for slow phones.
const CALL_MILLIS = 200
let BASE_NOW = Date.now()
let BASE_TZ = -new Date().getTimezoneOffset()
let BASE_DATA = null

function sandbox() {
  const context = vm.createContext(Object.create(null), { codeGeneration: { strings: true, wasm: false } })
  vm.runInContext(RUNTIME_SOURCE, context, { filename: 'runtime.js' })
  return context
}

function call(context, fn, args, millis) {
  context.__args = JSON.stringify(args)
  try {
    const out = vm.runInContext(
      `(function () { var a = JSON.parse(__args); return JSON.stringify(MobiusWidgetRuntime.${fn}.apply(null, a)) })()`,
      context, { timeout: millis })
    return JSON.parse(out)
  } catch (e) {
    const timedOut = /timed out/i.test(String(e && e.message))
    return { ok: false, errors: [{ path: 'script', message: timedOut ? `A call took over ${millis} ms.` : String(e && e.message || e) }] }
  }
}

function ctxFor(size, overrides = {}, seed = 1) {
  const data = BASE_DATA === null ? {} : { data: BASE_DATA, dataAt: BASE_NOW }
  return { now: BASE_NOW, tzOffset: BASE_TZ, size, seed, platform: 'test', ...data, ...overrides }
}

function when(ctx) {
  const local = new Date(ctx.now + ctx.tzOffset * 60000)
  const sign = ctx.tzOffset >= 0 ? '+' : '-'
  const off = Math.abs(ctx.tzOffset)
  const zone = `UTC${sign}${String(Math.floor(off / 60)).padStart(2, '0')}:${String(off % 60).padStart(2, '0')}`
  return `${local.toISOString().slice(0, 16).replace('T', ' ')} ${zone}`
}

function clock(ms) {
  const total = Math.max(0, Math.floor(ms / 1000))
  const two = n => String(n).padStart(2, '0')
  const h = Math.floor(total / 3600)
  return h ? `${h}:${two(Math.floor(total / 60) % 60)}:${two(total % 60)}` : `${two(Math.floor(total / 60))}:${two(total % 60)}`
}

function taps(tree, out = []) {
  if (!tree) return out
  if (tree.type === 'button' && tree.action) out.push({ label: tree.label, action: tree.action })
  for (const child of tree.children || []) taps(child, out)
  return out
}

function gridCell(tree, r, c) {
  if (!tree) return null
  if (tree.grid) {
    const cell = tree.children[r] && tree.children[r].children[c]
    if (cell) return cell
  }
  for (const child of tree.children || []) {
    const found = gridCell(child, r, c)
    if (found) return found
  }
  return null
}

function findTap(tree, wanted) {
  const cell = /^r(\d+)c(\d+)$/.exec(wanted)
  if (cell) {
    const node = gridCell(tree, Number(cell[1]), Number(cell[2]))
    return node && node.type === 'button' && node.action ? { label: node.label, action: node.action } : null
  }
  return taps(tree).find(t => t.label === wanted)
}

// A rough text picture: rows side by side, columns stacked, buttons in [ ].
// Grid cells show their label, □ when empty and tappable, · when empty and not;
// a timer shows what it reads at the step's time.
function picture(node, now = BASE_NOW) {
  if (!node) return ['']
  switch (node.type) {
    case 'text': return [node.text]
    case 'timer': return [`⏱ ${clock(node.direction === 'up' ? now - node.target : node.target - now)}`]
    case 'button': return [node.style === 'cell' ? (node.label || (node.action ? '□' : '·')).padEnd(2) : `[${node.label}]${node.action ? '' : '(off)'}`]
    case 'progress': return [`${'█'.repeat(Math.round(node.value * 10))}${'░'.repeat(10 - Math.round(node.value * 10))}`]
    case 'spacer': return node.fill ? [''] : []
    case 'row': {
      const parts = node.children.map(child => picture(child, now))
      const height = Math.max(1, ...parts.map(p => p.length))
      const widths = parts.map(p => Math.max(0, ...p.map(l => [...l].length)))
      return Array.from({ length: height }, (_, i) => parts.map((p, j) => (p[i] || '').padEnd(widths[j])).join(' ').trimEnd())
    }
    default: return node.children ? node.children.flatMap(child => picture(child, now)) : []
  }
}

function checkSpec(spec) {
  const context = sandbox()
  const checked = call(context, 'check', [spec], 1000)
  const report = { ok: checked.ok !== false, errors: checked.errors || [], warnings: [], when: when(ctxFor('large')), sizes: {} }
  if (!report.ok) return report
  const live = Boolean(spec.data)
  if (live && BASE_DATA === null) report.warnings.push({ path: 'data', message: 'No --data-file given, so this checked the widget without data only.' })
  for (const size of SIZES) {
    if (!spec.layouts[size]) continue
    const first = call(context, 'step', [spec, null, null, ctxFor(size)], CALL_MILLIS)
    const entry = { tree: first.tree, state: first.state, errors: first.errors || [], warnings: first.warnings || [], taps: 0, walk: [] }
    report.sizes[size] = entry
    if (!first.ok) { report.ok = false; continue }
    entry.taps = taps(first.tree).length
    // Before the first fetch, or offline from the start: the same widget with no data.
    if (live && BASE_DATA !== null) {
      const bare = call(context, 'step', [spec, null, null, ctxFor(size, { data: null, dataAt: null })], CALL_MILLIS)
      entry.noData = { tree: bare.tree }
      if (!bare.ok) { report.ok = false; entry.errors.push(...(bare.errors || []).map(e => ({ ...e, path: `without data: ${e.path}` }))) }
    }
    // Random walks: each tap is one turn; a different seed per walk and per step.
    let played = first.state
    for (let w = 0; w < WALKS; w++) {
      let state = first.state
      let tree = first.tree
      let rng = w * 7919 + 17
      for (let i = 0; i < WALK_TAPS; i++) {
        const choices = taps(tree)
        if (!choices.length) break
        rng = (rng * 1103515245 + 12345) >>> 0
        const choice = choices[rng % choices.length]
        if (choice.action.open) continue
        const next = call(context, 'step', [spec, state, choice.action, ctxFor(size, { now: BASE_NOW + i * 60000 }, rng)], CALL_MILLIS)
        if (!next.ok) {
          report.ok = false
          entry.walk.push({ after: choice.label || choice.action.name, action: choice.action, errors: next.errors })
          break
        }
        state = next.state
        tree = next.tree
      }
      if (w === 0) played = state
    }
    // A day later, with the state the first random game left, for views that
    // depend on the date (day rollover, history, trimming old days).
    const laterCtx = ctxFor(size, { now: BASE_NOW + 86400000 })
    const later = call(context, 'step', [spec, played, null, laterCtx], CALL_MILLIS)
    entry.nextDay = { when: when(laterCtx), tree: later.tree }
    if (!later.ok) { report.ok = false; entry.errors.push(...later.errors.map(e => ({ ...e, path: `next day: ${e.path}` }))) }
  }
  return report
}

function runScenario({ spec, state = null, ctx: startCtx = {}, steps = [] }) {
  const context = sandbox()
  const results = []
  // The ctx carries over between steps; a step's ctx changes only what it names.
  let ctx = ctxFor((steps[0] && steps[0].ctx && steps[0].ctx.size) || 'large', startCtx)
  const describe = (label, c) => `${label} · ${when(c)} · ${c.size}`
  const first = call(context, 'step', [spec, state, null, { ...ctx, seed: ctx.seed }], CALL_MILLIS)
  results.push({ step: describe('start', ctx), now: ctx.now, ...first })
  state = first.state
  steps.forEach((s, i) => {
    ctx = { ...ctx, ...(s.ctx || {}) }
    const stepCtx = { ...ctx, seed: s.ctx && s.ctx.seed != null ? s.ctx.seed : (startCtx.seed != null ? startCtx.seed : i + 2) }
    let action = s.action || null
    let label = action ? `action ${action.name}` : 'view'
    if (s.tap != null) {
      label = `tap ${s.tap}`
      // Find the target in what the phone shows at this step's time and size.
      const shown = call(context, 'step', [spec, state, null, stepCtx], CALL_MILLIS)
      const found = shown.tree && findTap(shown.tree, String(s.tap))
      if (!found) {
        results.push({ step: describe(label, stepCtx), now: stepCtx.now, ok: true, state, tree: shown.tree,
          note: 'Nothing to tap there (no enabled button with that label or cell), so nothing happens.' })
        return
      }
      if (found.action.open) {
        results.push({ step: describe(label, stepCtx), now: stepCtx.now, ok: true, state, tree: shown.tree, opens: found.action.open })
        return
      }
      action = found.action
    }
    const next = call(context, 'step', [spec, state, action, stepCtx], CALL_MILLIS)
    results.push({ step: describe(label, stepCtx), now: stepCtx.now, ...next })
    if (next.state !== undefined && next.state !== null) state = next.state
  })
  return { ok: results.every(r => r.ok !== false), results }
}

const short = value => { const j = JSON.stringify(value); return j && j.length > 400 ? `${j.slice(0, 400)}…` : j }

function textReport(mode, report) {
  const lines = [report.ok ? 'OK' : 'PROBLEMS FOUND']
  if (mode === 'check') {
    lines.push(`(at ${report.when}; set --now=<ms> --tz=<minutes> to check another time)`)
    for (const e of report.errors) lines.push(`  ${e.path}: ${e.message}`)
    for (const w of report.warnings || []) lines.push(`  ~ ${w.path}: ${w.message}`)
    for (const [size, entry] of Object.entries(report.sizes)) {
      lines.push('', `== ${size} (${entry.taps} tappable)`)
      lines.push(...picture(entry.tree).map(l => `  ${l}`))
      for (const e of entry.errors) lines.push(`  ! ${e.path}: ${e.message}`)
      for (const w of entry.warnings) lines.push(`  ~ ${w.path}: ${w.message}`)
      for (const f of entry.walk) lines.push(`  ! after tapping ${JSON.stringify(f.action)}: ${f.errors.map(e => `${e.path}: ${e.message}`).join('; ')}`)
      if (entry.noData && entry.noData.tree) {
        lines.push('  -- without data (before the first fetch, or offline):')
        lines.push(...picture(entry.noData.tree).map(l => `  ${l}`))
      }
      if (entry.nextDay && entry.nextDay.tree) {
        lines.push(`  -- a day later, after the first random game (${entry.nextDay.when}):`)
        lines.push(...picture(entry.nextDay.tree, BASE_NOW + 86400000).map(l => `  ${l}`))
      }
    }
  } else {
    for (const r of report.results) {
      lines.push('', `== ${r.step}${r.opens ? ` → opens ${r.opens}` : ''}`)
      if (r.note) lines.push(`  (${r.note})`)
      if (r.tree) lines.push(...picture(r.tree, r.now).map(l => `  ${l}`))
      for (const e of r.errors || []) lines.push(`  ! ${e.path}: ${e.message}`)
      lines.push(`  state: ${short(r.state)}`)
    }
  }
  return lines.join('\n')
}

function main() {
  const [mode, ...flags] = process.argv.slice(2)
  for (const flag of flags) {
    const m = /^--(now|tz)=(-?\d+)$/.exec(flag)
    if (m && m[1] === 'now') BASE_NOW = Number(m[2])
    if (m && m[1] === 'tz') BASE_TZ = Number(m[2])
    const d = /^--data-file=(.+)$/.exec(flag)
    if (d) {
      try { BASE_DATA = JSON.parse(fs.readFileSync(d[1], 'utf8')) } catch (e) {
        process.stdout.write(JSON.stringify({ ok: false, errors: [{ path: 'data', message: `--data-file is not readable JSON: ${e.message}` }] }) + '\n')
        process.exit(1)
      }
    }
  }
  if (mode !== 'check' && mode !== 'run') {
    process.stderr.write('usage: node cli.js check|run [--text] [--now=<ms>] [--tz=<minutes>] [--data-file=<path>] < input.json\n')
    process.exit(2)
  }
  let input
  try { input = JSON.parse(fs.readFileSync(0, 'utf8')) } catch (e) {
    process.stdout.write(JSON.stringify({ ok: false, errors: [{ path: '', message: `Input is not JSON: ${e.message}` }] }) + '\n')
    process.exit(1)
  }
  const report = mode === 'check' ? checkSpec(input) : runScenario(input)
  process.stdout.write((flags.includes('--text') ? textReport(mode, report) : JSON.stringify(report)) + '\n')
  process.exit(report.ok ? 0 : 1)
}

if (require.main === module) main()
module.exports = { checkSpec, runScenario, picture }
