// The chat holds still whatever order things happen in: turns starting,
// writing, asking and ending, answers submitted, slow reads, a restart, the
// page hidden, another chat opened and left. Each seed is one fixed random
// order of those, on a phone or a desktop, watched on every frame. Two rules:
// an answer submitted never disappears again, and nothing but the reader's own
// scroll moves what they read down by JUMP or more. Most seeds kept here broke
// a rule while a running turn hid the open questions without holding their room.
//
// To look for new orders: HOLDS_STILL_SEEDS=100-140 with this file alone.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './ownerMountHarness.js'

const JUMP = 100
const STEPS = 16
const [FROM, TO] = (process.env.HOLDS_STILL_SEEDS || '').split('-').map(Number)
const SEEDS = FROM ? Array.from({ length: (TO || FROM) - FROM + 1 }, (_, i) => FROM + i) : [10, 13, 14, 18, 20, 27, 28, 31, 33, 103, 110]

const shell = await mountedShell(() => 'ownerBlockRestart.fixture.jsx', 'the chat holds still')

/** Repeatable random numbers in [0, 1) (mulberry32). */
function random(seed) {
  let state = seed | 0
  return () => {
    state = (state + 0x6D2B79F5) | 0
    let mixed = Math.imul(state ^ (state >>> 15), 1 | state)
    mixed = (mixed + Math.imul(mixed ^ (mixed >>> 7), 61 | mixed)) ^ mixed
    return ((mixed ^ (mixed >>> 14)) >>> 0) / 4294967296
  }
}

/** Watch the visible chat on every frame; `window.watch.faults` is what broke
 * a rule, with the step it happened in. */
const watch = page => page.evaluate(jump => {
  const seen = window.watch = { faults: [], frames: 0, step: 'open', reading: false, sent: new Set() }
  const visible = node => node.checkVisibility({ checkVisibilityCSS: true, checkOpacity: true })
  let before = null
  const read = () => {
    requestAnimationFrame(read)
    const scroller = [...document.querySelectorAll('.chat__scroll')].find(visible)
    if (!scroller?.querySelector('[data-key]') || scroller.textContent.includes('Another reply.')) { before = null; return }
    seen.frames += 1
    const box = scroller.getBoundingClientRect()
    // The block is read by its questions: one answered leaves it for a record
    // in the same place, and the block itself then starts below that.
    const rows = new Map([...scroller.querySelectorAll('[data-request-id], [data-key]:not(:has([data-request-id]))')].map(row => {
      const { top, bottom } = row.getBoundingClientRect()
      return [row.dataset.requestId || row.dataset.key, { top: top - box.top, bottom: bottom - box.top }]
    }))
    const cards = new Set([...scroller.querySelectorAll('[data-request-id]')].filter(visible).map(card => card.dataset.requestId))
    const now = { rows, cards, height: box.height }
    if (before) {
      // The first row on screen in both frames is what the reader reads.
      const held = [...before.rows].find(([key, row]) => row.bottom > 0 && row.top < before.height && rows.has(key))
      if (held && !seen.reading && Math.abs(now.height - before.height) < 2) {
        const by = Math.round(rows.get(held[0]).top - held[1].top)
        if (by >= jump) seen.faults.push(`${seen.step}: ${held[0]} moved down ${by}px`)
      }
      for (const id of seen.sent) if (before.cards.has(id) && !cards.has(id)) seen.faults.push(`${seen.step}: ${id} vanished`)
    }
    before = now
  }
  read()
}, JUMP)

/** What can happen, each a step that is skipped when it cannot apply. */
function steps(page, next) {
  const pick = list => list[Math.floor(next() * list.length)]
  let turns = 0
  let asks = 0
  const openChat = title => page.evaluate(name => {
    [...document.querySelectorAll('.drawer *, nav *, aside *')].find(node => !node.children.length && node.textContent === name)
      ?.dispatchEvent(new MouseEvent('click', { bubbles: true }))
  }, title)
  const inTurn = (action, value) => page.evaluate(([name, arg]) => {
    if (window.server.state.running) window.turn[name](arg)
  }, [action, value])
  return {
    pick,
    async submit() {
      const all = next() < 0.5
      const picked = await page.evaluate(every => {
        const shown = [...document.querySelectorAll('.owner-requests [data-request-id]')]
          .filter(card => card.checkVisibility({ checkVisibilityCSS: true }) && card.querySelector('[role="radio"], [role="checkbox"]'))
        const chosen = every ? shown : shown.slice(0, 1)
        for (const card of chosen) card.querySelector('[role="radio"], [role="checkbox"]').click()
        return chosen.map(card => card.dataset.requestId)
      }, all)
      if (!picked.length) return
      await page.waitForTimeout(60)
      await page.evaluate(ids => {
        const button = [...document.querySelectorAll('.owner-requests .qcard__submit')]
          .find(node => node.checkVisibility({ checkVisibilityCSS: true }) && !node.disabled)
        if (!button) return
        for (const id of ids) window.watch.sent.add(id)
        button.click()
      }, picked)
    },
    start: () => page.evaluate(id => {
      if (!window.server.state.running && !window.server.state.down) window.turn.start(id)
    }, `turn-${turns += 1}`),
    text: () => inTurn('text', 'More words about the notes and what changed in them. '.repeat(pick([1, 4, 30]))),
    ask() {
      const at = asks += 1
      return inTurn('ask', { id: `r-n${at}`, key: `n${at}`, kind: at % 2 ? 'approval' : 'question', revision: 1, action_key: `site:n${at}`,
        prompt: `New item ${at}: is this one fine too?`, options: [
          { id: '0', label: 'Yes', description: 'Do it now.' }, { id: '1', label: 'Not now', description: 'Later.' }] })
    },
    end: () => inTurn('end'),
    changed: () => page.evaluate(() => { window.server.changed() }),
    slow: () => page.evaluate(([read, answer]) => {
      window.server.readDelay = read
      window.server.answerDelay = answer
    }, [pick([0, 0, 300, 900]), pick([0, 0, 400])]),
    async away() {
      await openChat('Other chat')
      await page.waitForTimeout(pick([80, 500]))
      await openChat('Release notes')
      await page.waitForTimeout(500)
    },
    async hide() {
      await page.evaluate(() => window.setHidden(true))
      await page.waitForTimeout(150)
      await page.evaluate(() => window.setHidden(false))
    },
    restart: () => page.evaluate(async id => {
      if (window.server.state.down) return
      const resumes = window.server.state.running
      window.server.restart()
      await new Promise(done => setTimeout(done, 300))
      window.server.up(resumes ? id : null)
    }, `resumed-${turns += 1}`),
    async scroll() {
      const by = pick([-500, -150, 300, 5000])
      await page.evaluate(() => { window.watch.reading = true })
      const { width } = page.viewportSize()
      await page.mouse.move(width > 1000 ? 900 : 180, 300)
      await page.mouse.wheel(0, by)
      await page.waitForTimeout(450)
      await page.evaluate(() => { window.watch.reading = false })
    },
  }
}
// As often as each comes up in use.
const DECK = ['submit', 'submit', 'submit', 'start', 'start', 'text', 'text', 'text', 'ask', 'ask', 'end', 'end', 'end',
  'changed', 'slow', 'away', 'hide', 'restart', 'scroll']

for (const seed of SEEDS) {
  test(`holds still in random order ${seed}`, { skip: shell.skip, timeout: 120000 }, async () => {
    const next = random(seed)
    const phone = next() < 0.5
    const context = await shell.browser.newContext({ viewport: phone ? { width: 390, height: 844 } : { width: 1440, height: 900 },
      isMobile: phone, hasTouch: phone, deviceScaleFactor: 1 })
    try {
      const page = await context.newPage()
      const items = 1 + Math.floor(next() * 3)
      await page.goto(`${shell.origin}/shell/?chat=restart&items=${items}&long=${next() < 0.4 ? 1 : 0}`)
      await page.waitForSelector('[data-request-id]', { timeout: 60000 })
      await settled(page)
      if (next() < 0.6) {
        // A reader who scrolled to the end themselves.
        await page.evaluate(() => {
          const scroller = [...document.querySelectorAll('.chat__scroll')].find(node => node.checkVisibility())
          scroller.dispatchEvent(new WheelEvent('wheel', { deltaY: 9999, bubbles: true }))
          scroller.scrollTop = scroller.scrollHeight
        })
        await page.waitForTimeout(400)
      }
      await watch(page)
      const can = steps(page, next)
      const took = []
      for (let i = 0; i < STEPS; i += 1) {
        const name = can.pick(DECK)
        took.push(name)
        await page.evaluate(step => { window.watch.step = step }, `${i} ${name}`)
        await can[name]()
        await page.waitForTimeout(can.pick([20, 120, 500, 900]))
      }
      await page.waitForTimeout(1200)
      const { faults, frames } = await page.evaluate(() => ({ faults: window.watch.faults, frames: window.watch.frames }))
      assert.ok(frames > 100, `the chat was watched on ${frames} frames`)
      assert.deepEqual(faults, [], `steps: ${took.join(', ')}`)
    } finally {
      await context.close()
    }
  })
}
