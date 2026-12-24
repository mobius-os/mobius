// Möbius's confirmation, opened in Chromium as the app opens it. A question
// longer than the screen (Move… into a deep new folder) starts in view and
// scrolls inside the card, with Cancel and the action still on screen, so the
// whole question can be read before it is answered, by touch or by keyboard.
// A short question keeps its compact card and its two tab stops, and long
// details (what the action would do) scroll below a question that keeps its
// height.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell } from '../../ChatView/__tests__/mountedShellHarness.js'

// The harness serves its fixtures from ChatView/__tests__; this one sits beside this test.
const shell = await mountedShell(() => '../../ui/__tests__/confirmDialog.fixture.jsx', 'the confirmation dialog test')
const { skip } = shell

const deepFolder = Array.from({ length: 70 }, (_, level) => `folder-${String(level).padStart(2, '0')}-name`).join('/')
const longQuestion = {
  title: 'Create a new folder?',
  message: `There is no folder “${deepFolder}” in this project now. Moving “notes.md” there creates it.`,
}

async function ask({ width, height, ...question }) {
  const context = await shell.browser.newContext({ viewport: { width, height }, reducedMotion: 'reduce' })
  const page = await context.newPage()
  await page.goto(`${shell.origin}/shell/`)
  await page.waitForFunction(() => typeof window.ask === 'function')
  await page.evaluate(asked => window.ask(asked), question)
  // Open: the dialog has taken the focus (Cancel) and measured what overflows.
  await page.waitForFunction(() => document.activeElement?.classList.contains('confirm-dialog__button'))
  await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))))
  return { page, context }
}

// Measured as the dialog opens, before anything scrolls.
function layout(page) {
  return page.evaluate(() => {
    const box = selector => document.querySelector(selector).getBoundingClientRect()
    const overflows = element => (element ? element.scrollHeight > element.clientHeight + 1 : null)
    return {
      card: box('.confirm-dialog').toJSON(),
      title: box('.confirm-dialog__title').top,
      buttons: [...document.querySelectorAll('.confirm-dialog__button')].map(button => {
        const { top, bottom } = button.getBoundingClientRect()
        return { top, bottom }
      }),
      questionScrolls: overflows(document.querySelector('.confirm-dialog__body')),
      detailsScroll: overflows(document.querySelector('.confirm-dialog__details')),
    }
  })
}

const focused = page => page.evaluate(() => {
  const element = document.activeElement
  if (element.classList.contains('confirm-dialog__body')) return 'question'
  if (element.classList.contains('confirm-dialog__details')) return 'details'
  return element.textContent
})

// Scrolled to its end, by whatever moved it: the last of it is inside the area.
const scrolledToEnd = (page, selector) => page.waitForFunction(
  area => {
    const element = document.querySelector(area)
    return element.scrollTop > 0 && element.scrollTop + element.clientHeight >= element.scrollHeight - 1
  },
  selector,
  { timeout: 5000 },
)

function assertAnswersOnScreen(shown, height) {
  assert.ok(shown.card.top >= 0 && shown.card.bottom <= height, `the card fits the screen: ${JSON.stringify(shown.card)}`)
  for (const button of shown.buttons) assert.ok(button.top >= 0 && button.bottom <= height, `an answer is on screen: ${JSON.stringify(button)}`)
}

function assertOnScreen(shown, height) {
  assertAnswersOnScreen(shown, height)
  assert.ok(shown.title >= 0, `the question starts in view: ${shown.title}`)
}

test('a question longer than a phone screen starts in view and scrolls above the answers', { skip }, async () => {
  const height = 640
  const { page, context } = await ask({ width: 360, height, ...longQuestion })
  try {
    const shown = await layout(page)
    assertOnScreen(shown, height)
    assert.equal(shown.questionScrolls, true, 'the question scrolls inside the card')
    await page.evaluate(() => { const body = document.querySelector('.confirm-dialog__body'); body.scrollTop = body.scrollHeight })
    await scrolledToEnd(page, '.confirm-dialog__body')
    assertAnswersOnScreen(await layout(page), height)
  } finally {
    await context.close()
  }
})

test('a keyboard reaches the end of a long question and comes back to the answers', { skip }, async () => {
  const { page, context } = await ask({ width: 360, height: 640, ...longQuestion })
  try {
    assert.equal(await focused(page), 'Cancel', 'the dialog opens on Cancel')
    await page.keyboard.press('Shift+Tab')
    assert.equal(await focused(page), 'question', 'Shift+Tab reaches the question')
    await page.keyboard.press('End')
    await scrolledToEnd(page, '.confirm-dialog__body')
    await page.keyboard.press('Tab')
    assert.equal(await focused(page), 'Cancel', 'Tab returns to Cancel')
    await page.keyboard.press('Tab')
    assert.equal(await focused(page), 'Create and move')
    await page.keyboard.press('Tab')
    assert.equal(await focused(page), 'question', 'the focus stays in the dialog')
    assert.deepEqual(await page.evaluate(() => window.answers), [], 'reading the question answers nothing')
    await page.keyboard.press('Escape')
    await page.waitForFunction(() => window.answers.length === 1)
    assert.deepEqual(await page.evaluate(() => window.answers), [false], 'Escape still cancels')
  } finally {
    await context.close()
  }
})

test('a short question keeps a compact card and tabs only between its answers', { skip }, async () => {
  const { page, context } = await ask({ width: 1280, height: 800, title: 'Delete “notes.md”?', message: 'This cannot be undone.' })
  try {
    const shown = await layout(page)
    assert.equal(shown.questionScrolls, false)
    assert.ok(shown.card.height < 220, `the card is only as tall as its question: ${shown.card.height}`)
    const stops = []
    for (const key of ['Tab', 'Tab', 'Shift+Tab', 'Shift+Tab']) {
      await page.keyboard.press(key)
      stops.push(await focused(page))
    }
    assert.deepEqual(stops, ['Create and move', 'Cancel', 'Create and move', 'Cancel'])
  } finally {
    await context.close()
  }
})

test('long details scroll below the question, which keeps its height, and a keyboard reaches them', { skip }, async () => {
  const height = 640
  const { page, context } = await ask({
    width: 360, height, title: 'Build this app source?', message: 'These are the changes it would build.', detailLines: 120,
  })
  try {
    const shown = await layout(page)
    assertOnScreen(shown, height)
    assert.equal(shown.questionScrolls, false, 'the question is shown whole')
    assert.equal(shown.detailsScroll, true, 'the details scroll')
    await page.keyboard.press('Shift+Tab')
    assert.equal(await focused(page), 'details', 'Shift+Tab reaches the details')
    await page.keyboard.press('End')
    await scrolledToEnd(page, '.confirm-dialog__details')
    assertOnScreen(await layout(page), height)
  } finally {
    await context.close()
  }
})

test('a question with several actions answers the one chosen, and dismissing it answers none', { skip }, async () => {
  const context = await shell.browser.newContext({ viewport: { width: 390, height: 844 }, reducedMotion: 'reduce' })
  const page = await context.newPage()
  try {
    await page.goto(`${shell.origin}/shell/`)
    await page.waitForFunction(() => typeof window.choose === 'function')
    const question = {
      title: 'Bring back people who joined by link?',
      message: 'Before you deleted this project, 2 people joined by link.',
      choices: [
        { value: 'end', label: 'Recover without them', tone: 'danger' },
        { value: 'keep', label: 'Bring them back' },
      ],
    }
    const open = async () => {
      await page.evaluate(asked => window.choose(asked), question)
      await page.waitForFunction(() => document.activeElement?.textContent === 'Cancel')
    }
    await open()
    const shown = await layout(page)
    assert.equal(shown.buttons.length, 3)
    assertAnswersOnScreen(shown, 844)
    await page.getByRole('button', { name: 'Recover without them' }).click()
    await open()
    await page.getByRole('button', { name: 'Bring them back' }).click()
    await open()
    await page.keyboard.press('Escape')
    await open()
    await page.getByRole('button', { name: 'Cancel' }).click()
    // A plain confirmation still answers false when dismissed.
    await page.evaluate(() => window.ask({ title: 'Delete “notes.md”?' }))
    await page.waitForFunction(() => document.activeElement?.textContent === 'Cancel')
    await page.keyboard.press('Escape')
    await page.waitForFunction(() => window.answers.length === 5)
    assert.deepEqual(await page.evaluate(() => window.answers), ['end', 'keep', null, null, false])
  } finally {
    await context.close()
  }
})
