// A chat's key cards (LazyKeyQuestionCard.jsx) and an edit step's diff viewer
// (ToolBlock.jsx) download the first time a chat shows them, not with the
// shell. The real App and scroll controller run in Chromium over an in-page
// fake backend (onDemandCards.fixture.jsx); the test holds or fails those
// downloads:
// - while a key card's code downloads, its place says so and nothing in it
//   can be chosen or submitted; once here, the card answers the vault first
//   and its password never reaches the card's answer;
// - a failed download leaves a notice offering Reload in the card's place,
//   and the rest of the chat as it was;
// - when the cards replace their placeholders, a reader following the end
//   stays at the end, and a reader scrolled up below an earlier card stays
//   where they were, on a desktop and a phone-sized window;
// - an edit step opens only once its diff viewer is here, without moving its
//   row, and a failed download opens it with its plain input and result.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell, settled } from './mountedShellHarness.js'

const shell = await mountedShell(() => 'onDemandCards.fixture.jsx', 'the mounted on-demand cards test')
const { skip } = shell

const SIZES = [{ width: 1280, height: 900 }, { width: 426, height: 860 }]
const KEY_CARD_CODE = /\/src\/components\/ChatView\/KeyQuestionCard\.jsx/
const EDIT_VIEWER_CODE = /\/src\/components\/ChatView\/ToolEditPreview\.jsx/
// The Shell keeps a chat open in both workspace worlds mounted, and the hidden
// world's copy renders whatever transcript the query cache holds (after a
// reload, the one saved before it). Every look at the chat goes through the
// one surface the Shell marks as painted, never a retained hidden copy.
const CHAT = '[data-chat-surface="painted"]'
const UNLOCK_CARD = `${CHAT} .qcard:has-text("Unlock forecast_api for your agent?")`

async function open(viewport, { hold = [], fail = [] } = {}) {
  const page = await shell.browser.newPage({ viewport })
  const errors = []
  page.on('pageerror', error => { if (!/WebSocket closed without opened/.test(error.message)) errors.push(error.message) })
  const releases = []
  for (const pattern of hold) {
    let release
    const released = new Promise(resolve => { release = resolve })
    releases.push(release)
    await page.route(pattern, async route => {
      await released
      await route.continue().catch(() => {})
    })
  }
  for (const pattern of fail) await page.route(pattern, route => route.abort())
  await page.goto(`${shell.origin}/shell/?chat=keys`)
  await page.waitForFunction(CHAT => [...document.querySelectorAll(`${CHAT} .chat__list`)]
    .some(list => list.checkVisibility() && list.textContent.includes('The frost warning needs')), CHAT, { timeout: 60000 })
  return { page, errors, release: () => releases.forEach(release => release()) }
}

// A real reader gesture over the transcript, then its quiet edge.
async function wheel(page, deltaY) {
  const box = await page.locator(`${CHAT} .chat__scroll:has(.chat__msg)`).boundingBox()
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
  await page.mouse.wheel(0, deltaY)
  await page.waitForTimeout(400)
  await settled(page)
}

// Where the reader is, and where the first prose row containing `text` and
// the first key card slot sit in the chat.
function measure(page, text = '') {
  return page.evaluate(({ CHAT, text }) => {
    const list = [...document.querySelectorAll(`${CHAT} .chat__list`)].find(node => node.checkVisibility() && node.querySelector('.chat__msg'))
    const scroller = list.closest('.chat__scroll')
    const top = node => (node ? node.getBoundingClientRect().top - scroller.getBoundingClientRect().top : null)
    const target = text ? [...list.querySelectorAll('.chat__text')].find(node => node.textContent.includes(text)) : null
    const firstCard = list.querySelector('.chat__owner-card')
    return {
      top: top(target),
      firstCardBottom: firstCard ? firstCard.getBoundingClientRect().bottom - scroller.getBoundingClientRect().top : null,
      fromEnd: Math.round(scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight),
      mode: scroller.dataset.scrollMode,
    }
  }, { CHAT, text })
}

const cardsArrived = page => page.waitForSelector(`${UNLOCK_CARD} .qcard__submit`, { timeout: 30000 })

test('while its code downloads the key card cannot be answered; once here it unlocks the key and keeps the password out of the answer', { skip }, async () => {
  const { page, errors, release } = await open(SIZES[0], { hold: [KEY_CARD_CODE] })
  try {
    await settled(page)
    const loading = page.locator(`${CHAT} .chat__owner-card [role="status"]`, { hasText: 'Loading the key request…' })
    assert.equal(await loading.count(), 2, 'each key card holds its place with a loading line')
    assert.equal(await page.locator(`${CHAT} .chat__owner-card [role="radio"]`).count(), 0, 'no choice can be picked before the card is here')
    assert.equal(await page.locator(`${CHAT} .chat__owner-card .qcard__submit`).count(), 0, 'and there is nothing to submit')
    assert.equal(await page.locator(`${CHAT} .chat__owner-card`).filter({ hasText: 'Unlock forecast_api' }).count(), 0,
      'the card never shows as an ordinary question while it loads')

    release()
    await cardsArrived(page)
    await settled(page)
    const card = page.locator(UNLOCK_CARD)
    await card.locator('[role="radio"]', { hasText: 'Unlock' }).click()
    await card.getByPlaceholder('Your vault password').fill('correct horse battery')
    // The field made the card taller: bring all of it into view first, as
    // the owner would, since a card that moves waits again.
    await wheel(page, 4000)
    const submit = card.locator('.qcard__submit')
    // Submit wakes once the card has been still and untouched for a moment.
    await page.waitForFunction(CHAT => {
      const button = [...document.querySelectorAll(`${CHAT} .qcard`)].find(node => node.textContent.includes('Unlock forecast_api'))
        ?.querySelector('.qcard__submit')
      return button && !button.disabled && button.getAttribute('aria-disabled') !== 'true'
    }, CHAT, { timeout: 15000 })
    await submit.click()
    await page.waitForFunction(() => window.vault.sends.length === 1, null, { timeout: 15000 })
    const vault = await page.evaluate(() => window.vault)
    assert.deepEqual(vault.unlocks.map(call => call.password), ['correct horse battery'], 'the vault hears the password first')
    assert.match(vault.sends[0].content, /Unlock/, 'the card answers Unlock')
    assert.doesNotMatch(vault.sends[0].content, /correct horse/, 'the password never reaches the answer')

    const answered = page.locator(`${CHAT} .chat__owner-card`).filter({ hasText: 'Let your agent use forecast_api' })
    assert.equal(await answered.locator('[role="radio"]').count(), 2, 'a card answered earlier reads with its choices')
    assert.deepEqual(errors, [])
  } finally {
    await page.close()
  }
})

test('a key card whose code fails to download leaves a notice with Reload, and the chat as it was', { skip }, async () => {
  const { page, errors } = await open(SIZES[1], { fail: [KEY_CARD_CODE] })
  try {
    const notice = page.locator(`${CHAT} .chat__owner-card [role="alert"]`, { hasText: 'Couldn’t show this key request.' })
    await notice.first().waitFor({ timeout: 30000 })
    assert.equal(await notice.count(), 2, 'each key card says it could not load')
    assert.equal(await page.locator(`${CHAT} .chat__owner-card [role="radio"], ${CHAT} .chat__owner-card .qcard__submit`).count(), 0)
    for (const text of ['Station step 1, please.', 'Fine, I will use the free forecast instead.', 'The frost warning needs']) {
      assert.equal(await page.locator(`${CHAT} .chat__list`, { hasText: text }).count() > 0, true, `the chat still shows "${text}"`)
    }
    await page.unroute(KEY_CARD_CODE)
    await Promise.all([page.waitForEvent('load'), notice.first().getByRole('button', { name: 'Reload' }).click()])
    await cardsArrived(page)
    assert.deepEqual(errors, [])
  } finally {
    await page.close()
  }
})

for (const viewport of SIZES) {
  test(`a reader following the end stays there when the key card arrives (${viewport.width}px)`, { skip }, async () => {
    const { page, errors, release } = await open(viewport, { hold: [KEY_CARD_CODE] })
    try {
      await settled(page)
      await wheel(page, 4000)
      const before = await measure(page)
      assert.equal(before.mode, 'FOLLOW_BOTTOM', 'the reader follows the end')
      assert.ok(before.fromEnd <= 2, `the reader is at the end (${before.fromEnd} px from it)`)
      release()
      await cardsArrived(page)
      await settled(page)
      const after = await measure(page)
      assert.equal(after.mode, 'FOLLOW_BOTTOM', 'the reader still follows the end')
      assert.ok(after.fromEnd <= 2, `the reader is still at the end (${after.fromEnd} px from it)`)
      const submit = await page.locator(`${UNLOCK_CARD} .qcard__submit`).boundingBox()
      assert.ok(submit.y + submit.height <= viewport.height, `the whole card is in view (${submit.y + submit.height})`)
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })

  test(`a reader scrolled up below an earlier key card stays put when it arrives (${viewport.width}px)`, { skip }, async () => {
    const { page, errors, release } = await open(viewport, { hold: [KEY_CARD_CODE] })
    try {
      await settled(page)
      await wheel(page, 4000)
      const reading = 'Reply 6.'
      await wheel(page, (await measure(page, reading)).top - 120)
      const before = await measure(page, reading)
      assert.notEqual(before.mode, 'FOLLOW_BOTTOM', 'the reader has left the end')
      assert.ok(before.top > 0 && before.top < viewport.height / 2, `the reader reads a later reply (${before.top})`)
      assert.ok(before.firstCardBottom < 0, `the earlier card is above the screen (${before.firstCardBottom})`)
      release()
      await cardsArrived(page)
      await settled(page)
      const after = await measure(page, reading)
      assert.equal(await page.locator(`${CHAT} .chat__owner-card`).filter({ hasText: 'Let your agent use forecast_api' }).locator('[role="radio"]').count(), 2,
        'the earlier card has arrived')
      assert.ok(Math.abs(after.top - before.top) <= 1, `the reply the reader reads stays put (${before.top} -> ${after.top}, ${before.mode} -> ${after.mode})`)
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })
}

// Brings the edit step's closed row on screen, first opening the reply's
// activity line when the row sits inside one.
async function editStep(page) {
  await wheel(page, 4000)
  await wheel(page, (await measure(page, 'Reply 5.')).top - 200)
  const reply = page.locator(`${CHAT} .chat__msg`, { hasText: 'Reply 5.' })
  const step = reply.locator('button.chat__tool-header', { hasText: 'station.js' }).first()
  const line = reply.locator('.chat__activity-header').first()
  await step.or(line).first().waitFor()
  if (!await step.isVisible()) await line.click()
  await step.waitFor()
  await settled(page)
  return step
}

for (const viewport of SIZES) {
  test(`an edit step opens once its diff viewer is here, without moving (${viewport.width}px)`, { skip }, async () => {
    const { page, errors, release } = await open(viewport, { hold: [EDIT_VIEWER_CODE] })
    try {
      await settled(page)
      const step = await editStep(page)
      const before = (await step.boundingBox()).y
      await step.focus()
      await page.keyboard.press('Enter')
      await page.waitForFunction(CHAT => document.querySelector(`${CHAT} button.chat__tool-header[aria-busy="true"]`), CHAT)
      assert.equal(await step.getAttribute('aria-expanded'), 'false', 'the step waits for its viewer, closed')
      assert.equal(await page.locator(`${CHAT} .chat__tool-detail:not([hidden])`).count(), 0, 'with no placeholder to jump from')
      release()
      await page.waitForSelector(`${CHAT} .chat__tool-detail:not([hidden]) .diff-view`, { timeout: 30000 })
      await settled(page)
      assert.equal(await step.getAttribute('aria-expanded'), 'true')
      assert.ok(Math.abs((await step.boundingBox()).y - before) <= 1, `opening holds the step (${before} -> ${(await step.boundingBox()).y})`)
      const detail = page.locator(`${CHAT} .chat__tool-detail:not([hidden])`)
      assert.match(await detail.textContent(), /metric/, 'the diff shows the change')
      assert.doesNotMatch(await detail.textContent(), /Updated src\/station\.js/, 'the diff replaces the plain result')
      assert.deepEqual(errors, [])
    } finally {
      await page.close()
    }
  })
}

test('an edit step whose diff viewer fails to download opens with its plain input and result', { skip }, async () => {
  const { page, errors } = await open(SIZES[0], { fail: [EDIT_VIEWER_CODE] })
  try {
    await settled(page)
    const step = await editStep(page)
    await step.focus()
    await page.keyboard.press('Enter')
    await page.waitForSelector(`${CHAT} .chat__tool-detail:not([hidden])`, { timeout: 30000 })
    assert.equal(await step.getAttribute('aria-expanded'), 'true')
    assert.match(await page.locator(`${CHAT} .chat__tool-detail:not([hidden])`).textContent(), /Updated src\/station\.js/)
    const recorded = await page.evaluate(() => Object.values(sessionStorage).join('\n'))
    assert.match(recorded, /"where":"tool-edit-preview"/, 'the failed download is recorded')
    assert.deepEqual(errors, [])
  } finally {
    await page.close()
  }
})
