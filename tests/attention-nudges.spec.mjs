/**
 * Browser contract for sticky question / paused-turn attention nudges.
 *
 * The chat scroller extends behind an absolutely-positioned composer. The old
 * `scrollIntoView({ block: 'nearest' })` actions stopped once their card
 * intersected the scroll viewport, even though the composer still covered the
 * card's Submit or Resume action, leaving the reader roughly one composer-
 * height short of the tail.
 *
 * Run: scripts/playwright-local.sh --allow-local-e2e tests/attention-nudges.spec.mjs
 */
import { test, expect } from '@playwright/test'
import { createTaggedChat, attachCleanup } from './_chatTracker.mjs'
import { runtimeSnapshot } from './_chatTestPrerequisites.mjs'

const BASE = process.env.MOBIUS_URL || 'http://localhost:8001'

attachCleanup()
test.use({ serviceWorkers: 'block' })

const SCENARIOS = [
  {
    name: 'paused-turn',
    label: 'resume-nudge-tail',
    cardSelector: '.chat__resume',
    nudgeSelector: '.chat__resume-nudge',
    actionSelector: '.chat__resume',
    tailBlock: {
      type: 'error',
      message: 'Paused for a platform update.',
      resumable: true,
      pause: { kind: 'restart' },
    },
  },
  {
    name: 'question',
    label: 'question-nudge-tail',
    cardSelector: '.qcard',
    nudgeSelector: '.chat__question-nudge',
    actionSelector: '.qcard__submit',
    tailBlock: {
      type: 'question',
      question_id: 'attention-nudge-question',
      questions: [{
        id: 'attention_nudge_answer',
        question: 'Which option should we use?',
        header: 'Choice',
        multiSelect: false,
        options: [
          { label: 'First', description: 'Choose the first option.' },
          { label: 'Second', description: 'Choose the second option.' },
        ],
      }],
    },
  },
]

for (const scenario of SCENARIOS) {
  test(`${scenario.name} nudge clears the composer and lands at the physical tail`, async ({ page }) => {
    await page.setViewportSize({ width: 1512, height: 861 })
    await page.goto(BASE, { waitUntil: 'domcontentloaded' })
    await page.waitForFunction(
      () => !!(document.querySelector('[data-chat-surface="painted"] .chat__empty-wrap')
        || document.querySelector('[data-chat-surface="painted"] .chat__scroll')
        || document.querySelector('[data-chat-surface="painted"] .chat__form')),
      undefined,
      { timeout: 10000 },
    )

    const chat = await createTaggedChat(page, scenario.label)
    expect(chat?.id).toBeTruthy()

    const goalObjective = 'Keep the guarded service boundary stable'
    // Runtime and detail reads own the Goal presentation: the rail follows
    // `goal`, as the server sends it, not the /goal message text.
    const goal = {
      id: `${scenario.label}-goal`, revision: 1, objective: goalObjective,
      status: 'active', resumable: false,
    }
    const paragraphs = Array.from({ length: 42 }, (_, i) => ({
      type: 'text',
      content: `Attention history ${i + 1}. ${'Enough content to overflow the viewport. '.repeat(8)}`,
    }))
    const messages = [
      {
        role: 'user',
        content: `/goal ${goalObjective}`,
        ts: 1700000200000,
        cid: `${scenario.label}-user`,
        blocks: [{
          type: 'text',
          content: `/goal ${goalObjective}`,
        }],
      },
      {
        role: 'assistant',
        content: '',
        ts: 1700000200001,
        blocks: [...paragraphs, scenario.tailBlock],
      },
    ]
    const pendingQuestionId = scenario.tailBlock.type === 'question'
      ? scenario.tailBlock.question_id
      : null

    await page.route(new RegExp(`/api/chats/${chat.id}\\?limit=`), route => {
      if (route.request().method() !== 'GET') return route.continue()
      return route.fulfill({
        status: 200,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          messages,
          total: messages.length,
          offset: 0,
          // The build-phase rail is a live-run surface. Keep the fixture's
          // turn active; a durable question intentionally does not reattach
          // its stream, so its active goal owns the same progress rail.
          ...runtimeSnapshot({ running: true, pending_question_id: pendingQuestionId }),
          active_goal_objective: goalObjective,
          goal,
        }),
      })
    })
    await page.route(new RegExp(`/api/chats/${chat.id}/runtime$`), route => {
      if (route.request().method() !== 'GET') return route.continue()
      return route.fulfill({
        status: 200,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          ...runtimeSnapshot({ running: true, pending_question_id: pendingQuestionId }),
          active_goal_objective: goalObjective,
          goal,
        }),
      })
    })
    const streamBody = [
      `data: ${JSON.stringify({
        type: 'build_phase',
        label: 'Guarded service boundary ready — Tandoor migrated safely',
        ts: 1700000200002,
      })}\n\n`,
      'data: {"type":"catch_up_done"}\n\n',
      'data: {"type":"done"}\n\n',
    ].join('')
    await page.route(new RegExp(`/api/chats/${chat.id}/stream$`), route =>
      route.fulfill({
        status: 200,
        headers: {
          'Content-Type': 'text/event-stream',
          'Cache-Control': 'no-cache',
        },
        body: streamBody,
      }))

    await page.evaluate(chatId => {
      localStorage.setItem('moebius_active_chat', chatId)
    }, chat.id)
    await page.goto(`${BASE}/shell/?chat=${chat.id}`, { waitUntil: 'domcontentloaded' })

    await expect(page.locator('[data-chat-surface="painted"] .chat__scroll')).toBeVisible({ timeout: 15000 })
    await expect(page.locator(scenario.cardSelector)).toBeVisible({ timeout: 5000 })
    await page.waitForFunction(() => {
      const scroll = document.querySelector('[data-chat-surface="painted"] .chat__scroll')
      return !!scroll && scroll.scrollHeight > scroll.clientHeight + 1000
    }, undefined, { timeout: 5000 })

    // Put the attention card well below the viewport with the same gesture
    // signal the controller receives from a human scroll.
    await page.evaluate(() => {
      const scroll = document.querySelector('[data-chat-surface="painted"] .chat__scroll')
      if (!scroll) return
      scroll.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }))
      scroll.scrollTop = Math.max(
        0,
        scroll.scrollHeight - scroll.clientHeight - 1200,
      )
    })
    const nudge = page.locator(scenario.nudgeSelector)
    await expect(nudge).toBeVisible({ timeout: 5000 })
    // R5a exclusivity: the reader is far above the tail, but the visible
    // attention nudge owns the slot — jump-to-latest goes to the same place
    // with more context and must not stack beneath it.
    await expect(page.locator('.chat__jump-latest')).toHaveCount(0)
    const rail = page.locator('[data-chat-surface="painted"] .chat__progress-rail')
    const composer = page.locator('[data-chat-surface="painted"] .chat__pill')
    await expect(rail).toBeVisible({ timeout: 5000 })

    const [nudgeBox, railBox, composerBox] = await Promise.all([
      nudge.boundingBox(),
      rail.boundingBox(),
      composer.boundingBox(),
    ])
    expect((nudgeBox?.y ?? 0) + (nudgeBox?.height ?? 0)).toBeLessThan(railBox?.y)
    expect((railBox?.y ?? 0) + (railBox?.height ?? 0)).toBeLessThan(composerBox?.y)

    await nudge.click()

    // Measure the tail from fractional rects: the distance between the end of
    // the scroller's content and its bottom edge. scrollHeight and clientHeight
    // are whole numbers, so under the desktop shell's 90% root zoom their
    // difference can sit more than 1px from the true maximum scrollTop even
    // when the scroller is exactly at its tail.
    await page.waitForFunction(nudgeSelector => {
      const scroll = document.querySelector('[data-chat-surface="painted"] .chat__scroll')
      if (!scroll?.lastElementChild || document.querySelector(nudgeSelector)) return false
      const tailGap = scroll.getBoundingClientRect().bottom
        - scroll.lastElementChild.getBoundingClientRect().bottom
      return Math.abs(tailGap) <= 1
    }, scenario.nudgeSelector, { timeout: 5000 })

    const geometry = await page.evaluate(({ chatId, actionSelector }) => {
      const scroll = document.querySelector('[data-chat-surface="painted"] .chat__scroll')
      const action = document.querySelector(actionSelector)
      const composer = document.querySelector('[data-chat-surface="painted"] .chat__pill')
      let mode = null
      try {
        mode = JSON.parse(localStorage.getItem('chat-reading-position') || '{}')[chatId]
      } catch { /* assertion below reports null */ }
      const actionRect = action?.getBoundingClientRect()
      const composerRect = composer?.getBoundingClientRect()
      return {
        tailGap: scroll?.lastElementChild
          ? scroll.getBoundingClientRect().bottom
            - scroll.lastElementChild.getBoundingClientRect().bottom
          : null,
        actionBottom: actionRect?.bottom ?? null,
        composerTop: composerRect?.top ?? null,
        modeKind: mode?.kind ?? null,
      }
    }, { chatId: chat.id, actionSelector: scenario.actionSelector })

    expect(Math.abs(geometry.tailGap)).toBeLessThanOrEqual(1)
    expect(geometry.actionBottom).toBeLessThan(geometry.composerTop)
    expect(geometry.modeKind).toBe('ANCHOR_AT')
  })
}

// R5a jump-to-latest (contract v1.20): the floating control renders only while
// the reader holds a position away from the physical tail; tapping it explicitly
// re-enters FOLLOW_BOTTOM, after which the control retires itself.
test('jump-to-latest appears only away from the physical tail and resumes follow', async ({ page }) => {
  await page.setViewportSize({ width: 1512, height: 861 })
  await page.goto(BASE, { waitUntil: 'domcontentloaded' })
  await page.waitForFunction(
    () => !!(document.querySelector('[data-chat-surface="painted"] .chat__empty-wrap')
      || document.querySelector('[data-chat-surface="painted"] .chat__scroll')
      || document.querySelector('[data-chat-surface="painted"] .chat__form')),
    undefined,
    { timeout: 10000 },
  )

  const chat = await createTaggedChat(page, 'jump-to-latest-tail')
  expect(chat?.id).toBeTruthy()

  const paragraphs = Array.from({ length: 42 }, (_, i) => ({
    type: 'text',
    content: `Jump history ${i + 1}. ${'Enough content to overflow the viewport. '.repeat(8)}`,
  }))
  const messages = [
    {
      role: 'user',
      content: 'Please write the long review.',
      ts: 1700000300000,
      cid: 'jump-to-latest-user',
      blocks: [{ type: 'text', content: 'Please write the long review.' }],
    },
    {
      role: 'assistant',
      content: '',
      ts: 1700000300001,
      blocks: paragraphs,
    },
  ]

  await page.route(new RegExp(`/api/chats/${chat.id}\\?limit=`), route => {
    if (route.request().method() !== 'GET') return route.continue()
    return route.fulfill({
      status: 200,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        messages,
        total: messages.length,
        offset: 0,
        ...runtimeSnapshot(),
      }),
    })
  })
  await page.route(new RegExp(`/api/chats/${chat.id}/stream$`), route =>
    route.fulfill({
      status: 200,
      headers: {
        'Content-Type': 'text/event-stream',
        'Cache-Control': 'no-cache',
      },
      body: 'data: {"type":"catch_up_done"}\n\ndata: {"type":"done"}\n\n',
    }))

  await page.evaluate(chatId => {
    localStorage.setItem('moebius_active_chat', chatId)
  }, chat.id)
  await page.goto(`${BASE}/shell/?chat=${chat.id}`, { waitUntil: 'domcontentloaded' })

  await expect(page.locator('[data-chat-surface="painted"] .chat__scroll')).toBeVisible({ timeout: 15000 })
  await page.waitForFunction(() => {
    const scroll = document.querySelector('[data-chat-surface="painted"] .chat__scroll')
    return !!scroll && scroll.scrollHeight > scroll.clientHeight + 1000
  }, undefined, { timeout: 5000 })

  // R4's fallback lands the restored chat at the latest content. Wait for the
  // settled near-tail restore, then require the control absent: at the end of
  // the chat there is nothing to jump to.
  const jump = page.locator('.chat__jump-latest')
  await page.waitForFunction(() => {
    const scroll = document.querySelector('[data-chat-surface="painted"] .chat__scroll')
    return !!scroll
      && scroll.scrollHeight - scroll.clientHeight - scroll.scrollTop < 200
  }, undefined, { timeout: 5000 })
  await expect(jump).toHaveCount(0)

  // Scroll well above the tail with the same gesture signal the controller
  // receives from a human scroll.
  await page.evaluate(() => {
    const scroll = document.querySelector('[data-chat-surface="painted"] .chat__scroll')
    if (!scroll) return
    scroll.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }))
    scroll.scrollTop = Math.max(
      0,
      scroll.scrollHeight - scroll.clientHeight - 1200,
    )
  })
  await expect(jump).toBeVisible({ timeout: 5000 })

  await jump.click()

  // Landing is the physical tail, and the control retires itself there. This
  // explicit jump also re-engages the bottom-follow latch, matching the control
  // label: new output should remain visible after "Jump to latest".
  await page.waitForFunction(() => {
    const scroll = document.querySelector('[data-chat-surface="painted"] .chat__scroll')
    if (!scroll || document.querySelector('.chat__jump-latest')) return false
    return Math.abs(scroll.scrollHeight - scroll.clientHeight - scroll.scrollTop) <= 1
  }, undefined, { timeout: 5000 })

  const modeKind = await page.evaluate(chatId => {
    try {
      return JSON.parse(
        localStorage.getItem('chat-reading-position') || '{}',
      )[chatId]?.kind ?? null
    } catch { return null }
  }, chat.id)
  expect(modeKind).toBe('FOLLOW_BOTTOM')
})
