// What a notice looks like in Chromium (notice.fixture.jsx): only its icon
// wears the tone.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedFixture } from './mountedFixture.mjs'

const { skip, open } = await mountedFixture('notice.fixture.jsx')

const INK = 'rgb(1, 2, 3)', SURFACE = 'rgb(4, 5, 6)', EDGE = 'rgb(7, 8, 9)'
const TONES = { error: 'rgb(200, 0, 0)', warning: 'rgb(200, 100, 0)', success: 'rgb(0, 150, 0)', info: 'rgb(100, 0, 200)' }

test('only the icon wears the tone; the card and its text are drawn like every other card', { skip }, async () => {
  const page = await open()
  // The last rule is a theme's own colour for chat icons, which a status outranks.
  await page.addStyleTag({ content: `:root {
    --text: ${INK}; --surface: ${SURFACE}; --border: ${EDGE}; --border-light: ${EDGE};
    --danger: ${TONES.error}; --warning-fill: ${TONES.warning}; --green: ${TONES.success}; --accent: ${TONES.info};
  }
  :root .chat__lifecycle-icon { color: ${INK}; }` })
  const notices = await page.locator('.m-notice').evaluateAll(cards => cards.map(card => {
    const color = selector => getComputedStyle(card.querySelector(selector)).color
    const { backgroundColor, backgroundImage, boxShadow, borderTopColor, borderRightColor, borderBottomColor, borderLeftColor } = getComputedStyle(card)
    return {
      tone: card.dataset.tone, icon: color('svg'), title: color('.m-notice__title'), message: color('.m-notice__body'),
      fill: [backgroundColor, backgroundImage, boxShadow], edge: [borderTopColor, borderRightColor, borderBottomColor, borderLeftColor],
    }
  }))
  const drawn = Object.entries(TONES).map(([tone, icon]) => (
    { tone, icon, title: INK, message: INK, fill: [SURFACE, 'none', 'none'], edge: [EDGE, EDGE, EDGE, EDGE] }))
  assert.deepEqual(notices, [...drawn, ...drawn], 'with its own icon and with a chat card’s')
})
