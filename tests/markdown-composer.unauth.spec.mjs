/** Native browser contracts for the real Markdown composer, isolated from owner data and providers. */
import { test, expect } from '@playwright/test'
import { build } from '../frontend/node_modules/vite/dist/node/index.js'
import react from '../frontend/node_modules/@vitejs/plugin-react/dist/index.js'
import { composerValue, composerSelection, setComposerSelection } from './_composer.mjs'
import { fileURLToPath } from 'node:url'
const root = fileURLToPath(new URL('../frontend/', import.meta.url))
let assets

test.beforeAll(async () => {
  const result = await build({
    configFile: false, root, plugins: [react()], logLevel: 'silent', define: { 'process.env.NODE_ENV': JSON.stringify('production') },
    build: { write: false, minify: false, lib: {
      entry: `${root}/src/components/ChatView/__tests__/markdownComposer.fixture.jsx`,
      name: 'ComposerFixture', formats: ['es'],
    } },
  })
  const output = Array.isArray(result) ? result.flatMap(item => item.output) : result.output
  assets = {
    entry: output.find(item => item.type === 'chunk' && item.isEntry).fileName,
    files: new Map(output.map(item => ['/' + item.fileName, item.type === 'chunk' ? item.code : item.source])),
    css: output.filter(item => item.type === 'asset' && item.fileName.endsWith('.css')).map(item => item.source).join('\n'),
  }
})

// `holdEditor` (an empty object) delays the lazily loaded Markdown editor
// until `holdEditor.release()`, leaving the stand-in textarea in place.
async function open(page, { touch = false, holdEditor = null, query = '' } = {}) {
  if (touch) await page.addInitScript(() => {
    const original = window.matchMedia.bind(window)
    window.matchMedia = query => {
      const result = original(query)
      if (query.includes('pointer: coarse')) Object.defineProperty(result, 'matches', { value: true })
      return result
    }
  })
  await page.route('**/*', route => {
    const path = new URL(route.request().url()).pathname
    if (assets.files.has(path)) return route.fulfill({ contentType: path.endsWith('.css') ? 'text/css' : 'text/javascript', body: assets.files.get(path) })
    if (path === '/fixture.css') return route.fulfill({ contentType: 'text/css', body: assets.css })
    if (path !== '/') return route.abort()
    return route.fulfill({ contentType: 'text/html', body: `<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"><style>
      :root { --text:#eee; --bg:#161616; --surface:#222; --muted:#aaa; --accent:#9274f5; --border:#444; --border-light:#444; --mono:monospace; --font:Arial; }
      body { margin:0; padding:16px; background:var(--bg); color:var(--text); font-family:var(--font); }
      * { box-sizing:border-box; }
      </style><link rel="stylesheet" href="/fixture.css"></head><body><div id="root"></div><script type="module" src="/${assets.entry}"></script></body></html>` })
  })
  if (holdEditor) {
    const released = new Promise(resolve => { holdEditor.release = resolve })
    await page.route(/\/MarkdownComposer-[^/]*\.js$/, async route => { await released; await route.fallback() })
  }
  await page.goto('http://composer-fixture.test/' + query)
  const editor = page.getByRole('textbox', { name: 'Message Möbius…' })
  if (!holdEditor) await expect(page.locator('.cm-content')).toBeVisible()
  await expect(editor).toBeVisible()
  await editor.focus()
  return editor
}
const text = page => page.evaluate(() => window.composerFixture.text())
// The fixture sets React state from outside React's event handling, so the
// new text lands a moment later. Wait for it before anything that reads the
// box, or that read sees the previous draft.
async function replaceDraft(page, value) {
  await page.evaluate(next => window.composerFixture.replace(next), value)
  await expect.poll(() => text(page)).toBe(value)
}
const select = (page, from, to = from) => page.evaluate(([a,b])=>window.composerFixture.select(a,b), [from,to])
const paste = (page, values) => page.evaluate(values => {
  const data = new DataTransfer()
  for (const [type, value] of Object.entries(values)) data.setData(type, value)
  document.querySelector('.cm-content').dispatchEvent(new ClipboardEvent('paste', { bubbles:true, cancelable:true, clipboardData:data }))
}, values)

test('selection keeps readable theme text instead of inheriting the shell accent foreground', async ({ page }) => {
  const editor = await open(page)
  // Reproduce the global shell highlight competing with composer styling.
  await page.addStyleTag({ content: '::selection { background: #efebfe; color: #6c54c1; }' })
  const source = 'Plain **bold** text\nsecond line'
  await page.keyboard.insertText(source)
  for (const [theme, foreground, surface, mix] of [
    ['dark', '#ececec', '#171717', '40%'],
    ['light', '#202126', '#ffffff', '24%'],
  ]) {
    await page.evaluate(({ theme, foreground, surface }) => {
      document.documentElement.dataset.theme = theme
      document.documentElement.style.setProperty('--text', foreground)
      document.documentElement.style.setProperty('--surface', surface)
    }, { theme, foreground, surface })
    await select(page, 0, source.length)
    const colors = await editor.evaluate((element, mix) => {
      const expected = document.createElement('span')
      expected.style.cssText = `color:var(--text);background:color-mix(in srgb,var(--accent) ${mix},var(--surface))`
      element.append(expected)
      const target = getComputedStyle(expected)
      const want = { color: target.color, background: target.backgroundColor }
      expected.remove()
      return { want, actual: [element, ...element.querySelectorAll('.cm-line, .cm-md-strong, .cm-md-syntax')].map(node => {
        const style = getComputedStyle(node, '::selection')
        return { color: style.color, background: style.backgroundColor }
      }) }
    }, mix)
    for (const actual of colors.actual) expect(actual).toEqual(colors.want)
    expect(await text(page)).toBe(source)
    expect(await page.evaluate(() => window.composerFixture.selection())).toEqual({ start: 0, end: source.length })
  }
})

test('renders inline while preserving exact source, source selection and copy', async ({ page }) => {
  const editor = await open(page)
  const source = '# Heading\n**bold** _italic_ `code` [link](https://example.com)\n\nnext'
  await page.keyboard.insertText(source)
  await expect(editor.locator('.cm-md-strong')).toHaveText('bold')
  await expect(editor.locator('.cm-md-link')).toHaveText('link')
  expect(await text(page)).toBe(source)
  expect(await composerValue(editor)).toBe(source)
  await setComposerSelection(editor, 1, 2)
  expect(await composerSelection(editor)).toEqual({ start: 1, end: 2 })
  await select(page, 13)
  await expect(editor.locator('.cm-md-syntax').first()).toHaveText('**')
  await select(page, 0, source.length)
  const copied = await editor.evaluate(element => {
    const data = new DataTransfer()
    element.dispatchEvent(new ClipboardEvent('copy', { bubbles:true, cancelable:true, clipboardData:data }))
    return data.getData('text/plain')
  })
  expect(copied).toBe(source)
})

test('formatting, converted Markdown paste, undo and redo retain their exact edits', async ({ page }) => {
  await open(page)
  await page.keyboard.insertText('hello')
  await select(page, 0, 5)
  await page.keyboard.press('Control+b')
  await expect.poll(() => text(page)).toBe('**hello**')
  expect(await page.evaluate(()=>window.composerFixture.selection())).toEqual({ start:2, end:7 })
  await page.keyboard.press('Control+z')
  await expect.poll(() => text(page)).toBe('hello')
  await page.keyboard.press('Control+Shift+Z')
  await expect.poll(() => text(page)).toBe('**hello**')
  await select(page, 0, 9)
  await paste(page, { 'text/plain':'rich paste', 'text/markdown':'**rich paste**' })
  await expect.poll(() => text(page)).toBe('**rich paste**')
  await page.keyboard.press('Control+z')
  await expect.poll(() => text(page)).toBe('**hello**')
  expect(await page.evaluate(()=>window.composerFixture.intents.includes('input'))).toBe(true)
})

test('link paste wraps selected text, plain paste is literal, caret taps are respected', async ({ page }) => {
  const editor = await open(page)
  await page.keyboard.insertText('Review lesssons carefully')
  await select(page, 7, 15)
  await editor.evaluate(e => { e.blur(); e.focus() })
  expect(await page.evaluate(()=>window.composerFixture.selection())).toEqual({ start:7, end:15 })
  await page.keyboard.insertText('lessons')
  await expect.poll(() => text(page)).toBe('Review lessons carefully')
  await select(page, 7, 14)
  await paste(page, {'text/plain':'https://example.com'})
  await expect.poll(() => text(page)).toBe('Review [lessons](https://example.com) carefully')
  await page.keyboard.press('Control+z')
  await expect.poll(() => text(page)).toBe('Review lessons carefully')
  await select(page, 7, 14)
  await page.keyboard.down('Control')
  await page.keyboard.down('Shift')
  await page.keyboard.down('V')
  await paste(page, {'text/plain':'https://example.com'})
  await page.keyboard.up('V')
  await page.keyboard.up('Shift')
  await page.keyboard.up('Control')
  await expect.poll(() => text(page)).toBe('Review https://example.com carefully')
})

test('Enter sends exact Markdown, Shift+Enter inserts a line, sent text cannot return through undo', async ({ page }) => {
  await open(page)
  await page.keyboard.insertText('**message**')
  await page.keyboard.press('Shift+Enter')
  await page.keyboard.insertText('second line')
  await expect.poll(() => text(page)).toBe('**message**\nsecond line')
  await page.keyboard.press('Enter')
  await expect.poll(() => text(page)).toBe('')
  expect(await page.evaluate(()=>window.composerFixture.submissions)).toEqual(['**message**\nsecond line'])
  await page.keyboard.press('Control+z')
  expect(await text(page)).toBe('')
})

test.describe('while the Markdown editor is still loading', () => {
  test('the composer swap preserves the draft, caret, selection direction and focus', async ({ page }) => {
    const errors = []
    page.on('pageerror', error => errors.push(error.message))
    const hold = {}
    await open(page, { holdEditor: hold })
    const textarea = page.locator('textarea.chat__input')
    await expect(textarea).toBeFocused()
    await page.keyboard.type('hello world')
    // A backward selection over "world": typing replaces it after the swap.
    for (let i = 0; i < 5; i++) await page.keyboard.press('Shift+ArrowLeft')
    expect(await text(page)).toBe('hello world')
    hold.release()
    const content = page.locator('.cm-content')
    await expect(content).toBeVisible()
    await expect(textarea).toHaveCount(0)
    await expect(content).toBeFocused()
    expect(await text(page)).toBe('hello world')
    expect(await page.evaluate(() => window.composerFixture.selection())).toEqual({ start: 6, end: 11 })
    // The handed-over selection keeps its anchor at the end it started from.
    await page.keyboard.press('Shift+ArrowLeft')
    expect(await page.evaluate(() => window.composerFixture.selection())).toEqual({ start: 5, end: 11 })
    await page.keyboard.type('X')
    await expect.poll(() => text(page)).toBe('helloX')
    expect(errors).toEqual([])
  })

  test('the composer does not swap mid-composition and keeps the committed word', async ({ page }) => {
    const hold = {}
    await open(page, { holdEditor: hold, touch: true })
    const ime = await page.context().newCDPSession(page)
    await page.keyboard.type('draft ')
    await ime.send('Input.imeSetComposition', { text: 'wor', selectionStart: 3, selectionEnd: 3 })
    const editorArrived = page.waitForResponse(/\/MarkdownComposer-[^/]*\.js$/)
    hold.release()
    // Give the editor chunk time to arrive; the textarea must stay while composing.
    await editorArrived
    await page.waitForTimeout(200)
    await expect(page.locator('textarea.chat__input')).toHaveCount(1)
    await ime.send('Input.insertText', { text: 'word' })
    await expect(page.locator('.cm-content')).toBeFocused()
    expect(await text(page)).toBe('draft word')
    await page.keyboard.type('!')
    await expect.poll(() => text(page)).toBe('draft word!')
  })

  test('a send from the stand-in textarea submits the typed draft', async ({ page }) => {
    const hold = {}
    await open(page, { holdEditor: hold })
    await page.keyboard.type('sent early')
    await page.keyboard.press('Enter')
    await expect.poll(() => page.evaluate(() => window.composerFixture.submissions.slice())).toEqual(['sent early'])
    expect(await text(page)).toBe('')
    hold.release()
    await expect(page.locator('.cm-content')).toBeVisible()
  })
})

test.describe('Android Chrome', () => {
  test.use({ userAgent: 'Mozilla/5.0 (Linux; Android 16; Pixel 9) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Mobile Safari/537.36' })

  test('typing after a send or history recall reaches the box through EditContext', async ({ page }) => {
    const errors = []
    page.on('pageerror', error => errors.push(error.message))
    await open(page, { touch:true })
    const keyboardText = () => page.evaluate(() => document.querySelector('.cm-content').editContext?.text ?? null)
    await page.keyboard.type('first message')
    await expect(page.getByRole('button', { name:'Send' })).toBeVisible()
    expect(await keyboardText()).toBe('first message')
    await page.evaluate(() => window.composerFixture.replace(''))
    await expect.poll(() => text(page)).toBe('')
    await page.keyboard.type('next')
    await expect.poll(() => text(page)).toBe('next')
    expect(await keyboardText()).toBe('next')
    await page.evaluate(() => window.composerFixture.replace('older **message**'))
    await expect.poll(() => text(page)).toBe('older **message**')
    await page.keyboard.type('!')
    await expect.poll(() => text(page)).toBe('older **message**!')
    expect(await keyboardText()).toBe('older **message**!')
    await page.keyboard.press('Control+z')
    await page.keyboard.press('Control+z')
    expect(await text(page)).toBe('older **message**')
    expect(errors).toEqual([])
  })

  test('a word still being composed when the box is cleared does not corrupt the next word', async ({ page }) => {
    const errors = []
    page.on('pageerror', error => errors.push(error.message))
    await open(page, { touch:true })
    const ime = await page.context().newCDPSession(page)
    const compose = async word => {
      for (let i = 1; i <= word.length; i++) await ime.send('Input.imeSetComposition', { text: word.slice(0, i), selectionStart: i, selectionEnd: i })
    }
    await compose('hello')
    await ime.send('Input.insertText', { text: 'hello ' })
    await compose('world')
    await expect(page.getByRole('button', { name:'Send' })).toBeVisible()
    await expect.poll(() => text(page)).toBe('hello world')
    await page.evaluate(() => window.composerFixture.replace(''))
    await expect.poll(() => text(page)).toBe('')
    await compose('next')
    await ime.send('Input.insertText', { text: 'next' })
    await expect.poll(() => text(page)).toBe('next')
    expect(await page.evaluate(() => document.querySelector('.cm-content').editContext.text)).toBe('next')
    expect(errors).toEqual([])
  })
})

test('composition confirmation cannot send a desktop draft', async ({ page }) => {
  const editor = await open(page)
  const submissions = () => page.evaluate(() => window.composerFixture.submissions)
  await page.keyboard.insertText('draft')
  // A real composition: hand-dispatched events contradict each other about
  // whether one is running, and the editor believes them.
  const ime = await page.context().newCDPSession(page)
  await ime.send('Input.imeSetComposition', { text: '漢', selectionStart: 1, selectionEnd: 1 })
  await ime.send('Input.dispatchKeyEvent', { type: 'rawKeyDown', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 229 })
  expect(await submissions()).toEqual([])
  await ime.send('Input.insertText', { text: '漢' })
  await expect.poll(() => text(page)).toBe('draft漢')
  // Safari can report the confirming key after the composition has ended. Only
  // sending is checked: the editor drops this key's new line in Safari alone.
  await editor.dispatchEvent('keydown', { key: 'Enter', code: 'Enter', keyCode: 229 })
  expect(await submissions()).toEqual([])
})

test('touch Enter and composition do not submit; mobile spellcheck remains disabled', async ({ page }) => {
  const editor = await open(page, { touch:true })
  await expect(editor).toHaveAttribute('spellcheck','false')
  await page.keyboard.insertText('**mobile**')
  await page.keyboard.press('Enter')
  await expect.poll(() => text(page)).toBe('**mobile**\n')
  await editor.dispatchEvent('keydown', { key:'Enter', code:'Enter', isComposing:true })
  expect(await page.evaluate(()=>window.composerFixture.submissions)).toEqual([])
})

test('history at the visual edge restores the draft; in-text arrows move the caret', async ({ page }) => {
  await open(page)
  await page.keyboard.insertText('first\nsecond\nthird')
  await select(page, 10)
  await page.keyboard.press('ArrowUp')
  expect(await text(page)).toBe('first\nsecond\nthird')
  await select(page, 3)
  await page.keyboard.press('ArrowUp')
  await expect.poll(() => text(page)).toBe('older **message**')
  await page.keyboard.press('Escape')
  await expect.poll(() => text(page)).toBe('first\nsecond\nthird')
})

test('long input scrolls inside the capped composer and a controlled clear collapses it', async ({ page }) => {
  await open(page)
  await page.keyboard.insertText('a long line of text '.repeat(500))
  const geometry = await page.locator('.chat__markdown-input').evaluate(e=>({ height:e.getBoundingClientRect().height, max:parseFloat(getComputedStyle(e).maxHeight), scroller:e.querySelector('.cm-scroller').scrollHeight, client:e.querySelector('.cm-scroller').clientHeight }))
  expect(geometry.height).toBeLessThanOrEqual(geometry.max+1)
  expect(geometry.scroller).toBeGreaterThan(geometry.client)
  await page.evaluate(()=>window.composerFixture.replace(''))
  await expect.poll(async()=>page.locator('.chat__markdown-input').evaluate(e=>e.getBoundingClientRect().height)).toBeLessThan(50)
})


test('foreground reconciliation collapses stale empty-editor geometry', async ({ page }) => {
  await open(page)
  const host = page.locator('.chat__markdown-input')
  await host.evaluate(element => {
    element.style.height = '280px'
    element.closest('.chat__pill').setAttribute('data-composer-tall', '')
  })
  await expect(host).toHaveCSS('height', '280px')
  await page.evaluate(() => window.composerFixture.reconcile())
  await expect.poll(() => host.evaluate(element => ({
    collapsed: element.getBoundingClientRect().height < 60,
    tall: element.closest('.chat__pill').hasAttribute('data-composer-tall'),
  }))).toEqual({ collapsed: true, tall: false })
})

// Controls retain their own column; text rows never wrap around the action button.
// The field and Brain share one height: 44px on a phone, 36px wider (the same
// in the desktop shell, whose density step leaves these sizes alone).
for (const { width, field, pad, action, brainGlyph } of [
  { width: 390, field: '44px', pad: '3px', action: '36px', brainGlyph: '34px' },
  { width: 900, field: '36px', pad: '1px', action: '32px', brainGlyph: '30px' },
]) {
  test(`original single-row composer keeps controls beside the text at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 })
    const editor = await open(page)
    const pill = page.locator('.chat__pill')
    await expect(editor).toHaveCSS('font-size', '16px')
    await expect(pill).toHaveCSS('height', field)
    await expect(pill).toHaveCSS('padding-top', pad)
    await expect(pill).toHaveCSS('padding-bottom', pad)
    await expect(page.locator('.chat__mic')).toHaveCSS('width', action)
    await expect(page.locator('.chat__brain-usage')).toHaveCSS('width', field)
    await expect(page.locator('.chat__brain-usage')).toHaveCSS('height', field)
    await expect(page.locator('.chat__brain-usage > svg')).toHaveCSS('width', brainGlyph)
    await page.keyboard.insertText('A longer draft that wraps beside the action button. '.repeat(8))
    const layout = await editor.evaluate(element => {
      const action = element.closest('.chat__input-line').querySelector('.chat__input-actions').getBoundingClientRect()
      const bounds = element.getBoundingClientRect()
      const tops = new Set()
      const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT)
      let right = bounds.left
      for (let node; (node = walker.nextNode());) {
        for (let i = 0; i < node.length; i++) {
          const range = document.createRange()
          range.setStart(node, i); range.setEnd(node, i + 1)
          const rect = range.getBoundingClientRect()
          if (rect.width) { tops.add(rect.top); right = Math.max(right, rect.right) }
        }
      }
      return { right, editorRight: bounds.right, actionLeft: action.left, tops: [...tops].sort((a,b) => a-b) }
    })
    expect(layout.tops.length).toBeGreaterThan(2)
    expect(layout.editorRight).toBeLessThan(layout.actionLeft)
    expect(layout.right).toBeLessThan(layout.actionLeft)
    for (let i = 1; i < layout.tops.length; i++) expect(layout.tops[i] - layout.tops[i-1]).toBeCloseTo(23.2, 1)
    await page.evaluate(() => window.composerFixture.replace(''))
    await expect(pill).toHaveCSS('height', field)
  })
}


// Large text makes one line taller than the 32px action slot wider than a phone,
// yet still short of the tall state; the action stays centred on that line.
test('send stays centred beside one line of Large text wider than a phone', async ({ page }) => {
  await page.setViewportSize({ width: 900, height: 844 })
  await open(page)
  await page.evaluate(() => document.documentElement.style.setProperty('--m-chat-text-scale', '1.15'))
  await page.keyboard.insertText('One line')
  const { line, action } = await page.evaluate(() => {
    const centre = element => { const r = element.getBoundingClientRect(); return r.top + r.height / 2 }
    return { line: centre(document.querySelector('.chat__input-line')), action: centre(document.querySelector('.chat__send')) }
  })
  await expect(page.locator('[data-composer-tall]')).toHaveCount(0)
  expect(Math.abs(action - line)).toBeLessThan(0.5)
})

// The empty editor's caret is as tall as the letters: its line box is 1.1em,
// the rest of the leading is padding, and the placeholder lends its full
// leading back, so nothing moves and the field keeps its height. All of it
// stays in flow, so a multi-line insert into the empty editor adds no line.
test('the empty editor draws a short caret without moving the placeholder, the field or the text', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await open(page)
  const empty = await page.evaluate(() => {
    const line = document.querySelector('.cm-line')
    const placeholder = line.querySelector('.cm-placeholder')
    const box = element => element.getBoundingClientRect()
    return { lineHeight: getComputedStyle(line).lineHeight, line: box(line).height, lineTop: box(line).top,
      placeholderTop: box(placeholder).top, placeholder: box(placeholder).height,
      positioned: [line, placeholder, line.querySelector('.cm-widgetBuffer')].map(element => getComputedStyle(element).position) }
  })
  expect(empty.lineHeight).toBe('17.6px')
  expect(empty.line).toBeCloseTo(23.2, 1)
  expect(empty.placeholder).toBeCloseTo(23.2, 1)
  expect(empty.placeholderTop).toBeCloseTo(empty.lineTop, 1)
  expect(empty.positioned).toEqual(['static', 'static', 'static'])
  await page.keyboard.insertText('first\nsecond')
  expect(await text(page)).toBe('first\nsecond')
  expect(await page.locator('.cm-line').first().evaluate(line => getComputedStyle(line).lineHeight)).toBe('23.2px')
})

// A tap or long press beside the placeholder can leave the browser's caret
// after the placeholder widget, the same document position, which
// CodeMirror keeps (on Android for at least a second). The placeholder takes
// no room in the line, so wherever that caret sits it is drawn at the line's
// start, never at the end of the placeholder's text.
const ANDROID_CHROME = 'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Mobile Safari/537.36'
// Points along the empty line: on the placeholder's text, at its end, past
// it, and near the field's far edge (clear of the action's touch area).
const emptyLineTargets = page => page.evaluate(() => {
  const range = document.createRange()
  range.selectNodeContents(document.querySelector('.cm-placeholder'))
  const text = range.getBoundingClientRect()
  const line = document.querySelector('.cm-line').getBoundingClientRect()
  return { start: text.left, y: text.top + text.height / 2, xs: [text.left + text.width / 2, text.right - 2, text.right + 30, line.right - 24] }
})
// Where the browser draws the caret: the columns that differ between a
// capture of the line with the caret and one without. A DOM position says
// too little, since beside an inline box the caret is drawn at the box's
// edge. The caret blinks, so capture until it shows.
async function drawnCaretLeft(page, start) {
  // From just before the placeholder's text to the line's end, clear of the
  // field's rounded edge.
  const line = await page.locator('.cm-line').boundingBox()
  const left = Math.floor(start) - 6
  const clip = { x: left, y: Math.floor(line.y), width: Math.ceil(line.x + line.width) - left, height: Math.ceil(line.height) }
  for (let attempt = 0; attempt < 10; attempt++) {
    const shown = await page.screenshot({ clip, caret: 'initial' })
    const hidden = await page.screenshot({ clip, caret: 'hide' })
    const { columns, width } = await page.evaluate(async captures => {
      const [a, b] = await Promise.all(captures.map(async data => {
        const image = new Image()
        image.src = 'data:image/png;base64,' + data
        await image.decode()
        const context = new OffscreenCanvas(image.width, image.height).getContext('2d')
        context.drawImage(image, 0, 0)
        return context.getImageData(0, 0, image.width, image.height)
      }))
      const columns = new Set()
      for (let i = 0; i < a.data.length; i += 4) {
        if (a.data[i] !== b.data[i] || a.data[i + 1] !== b.data[i + 1] || a.data[i + 2] !== b.data[i + 2]) columns.add((i / 4) % a.width)
      }
      return { columns: [...columns], width: a.width }
    }, [shown.toString('base64'), hidden.toString('base64')])
    if (columns.length) {
      const scale = clip.width / width
      // One thin caret, nothing else that changed between the two captures.
      expect((Math.max(...columns) - Math.min(...columns) + 1) * scale).toBeLessThan(4)
      return clip.x + Math.min(...columns) * scale
    }
    await page.waitForTimeout(150)
  }
  return null
}
async function expectCaretAtLineStart(page, start) {
  const left = await drawnCaretLeft(page, start)
  expect(left).not.toBeNull()
  expect(Math.abs(left - start)).toBeLessThan(2)
  expect(await page.evaluate(() => window.composerFixture.selection())).toEqual({ start: 0, end: 0 })
  await expect(page.locator('.cm-content')).toBeFocused()
}
async function tap(page, x, y) {
  // Apart from the previous tap, so the two are not read as a double tap.
  await page.waitForTimeout(400)
  const clicked = page.evaluate(() => new Promise(resolve => document.addEventListener('click', resolve, { once: true, capture: true })))
  await page.touchscreen.tap(x, y)
  await clicked
}

test.describe('on an Android phone', () => {
  test.use({ hasTouch: true, isMobile: true, viewport: { width: 390, height: 844 }, userAgent: ANDROID_CHROME })
  async function openPhone(page) {
    await open(page, { touch: true })
    // The shell's footer form fills its row.
    await page.addStyleTag({ content: '.chat__form { width: 100%; }' })
    expect(await page.locator('.cm-content').evaluate(content => Boolean(content.editContext))).toBe(true)
    return emptyLineTargets(page)
  }

  test('a tap anywhere on the empty field draws the caret at the line start', async ({ page }) => {
    const { start, y, xs } = await openPhone(page)
    for (const x of xs) {
      await tap(page, x, y)
      await expectCaretAtLineStart(page, start)
    }
    expect(await text(page)).toBe('')
    await page.keyboard.insertText('first\nsecond')
    await expect.poll(() => text(page)).toBe('first\nsecond')
  })

  // Headless Chromium has no long-press gesture, so this replays what Android
  // does for one: the press puts the caret where it landed, here after the
  // placeholder, the touch is held, the context menu opens and the touch is
  // cancelled. That caret, untouched by any script, is drawn at the line's
  // start, and so is the caret once the press ends. (CodeMirror's own
  // Android timer may rewrite it a second later; the capture comes first.)
  test('a long press on the empty field draws the caret at the line start', async ({ page }) => {
    const { start, y, xs } = await openPhone(page)
    const touch = await page.context().newCDPSession(page)
    await touch.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x: xs[2], y }] })
    await page.evaluate(() => {
      const placeholder = document.querySelector('.cm-placeholder')
      getSelection().collapse(placeholder.parentNode, [...placeholder.parentNode.childNodes].indexOf(placeholder) + 1)
      window.caretMoves = 0
      for (const name of ['collapse', 'setBaseAndExtent', 'addRange', 'extend']) {
        const original = Selection.prototype[name]
        Selection.prototype[name] = function (...args) { window.caretMoves++; return original.apply(this, args) }
      }
    })
    await expectCaretAtLineStart(page, start)
    expect(await page.evaluate(() => window.caretMoves)).toBe(0)
    await page.waitForTimeout(300)
    await page.locator('.cm-line').dispatchEvent('contextmenu', { clientX: xs[2], clientY: y })
    await touch.send('Input.dispatchTouchEvent', { type: 'touchCancel', touchPoints: [] })
    await expectCaretAtLineStart(page, start)
    expect(await text(page)).toBe('')
  })

  test('the first word, typed or composed right after a tap, lands intact', async ({ page }) => {
    const { start, y, xs } = await openPhone(page)
    const ime = await page.context().newCDPSession(page)
    await tap(page, xs[2], y)
    for (const word of ['h', 'he', 'hel', 'hello']) await ime.send('Input.imeSetComposition', { text: word, selectionStart: word.length, selectionEnd: word.length })
    await ime.send('Input.insertText', { text: 'hello' })
    await expect.poll(() => text(page)).toBe('hello')
    expect(await page.evaluate(() => document.querySelector('.cm-content').editContext.text)).toBe('hello')
    await page.evaluate(() => window.composerFixture.replace(''))
    await expect.poll(() => text(page)).toBe('')
    await tap(page, xs[3], y)
    await expectCaretAtLineStart(page, start)
    await page.keyboard.insertText('typed')
    await expect.poll(() => text(page)).toBe('typed')
    expect(await page.evaluate(() => document.querySelector('.cm-content').editContext.text)).toBe('typed')
  })
})

test('a click anywhere on the empty field draws the caret at the line start', async ({ page }) => {
  await page.setViewportSize({ width: 900, height: 844 })
  await open(page, { query: '?shell' })
  const { start, y, xs } = await emptyLineTargets(page)
  for (const x of xs) {
    await page.mouse.click(x, y)
    await expectCaretAtLineStart(page, start)
  }
})

// The placeholder takes no room in the line, yet a field that sizes itself
// still takes the placeholder's width, and a narrow one grows to the
// wrapped placeholder's lines.
test('the placeholder still sizes a self-sizing field and wraps in a narrow one', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await open(page)
  const measure = () => page.evaluate(() => {
    const range = document.createRange()
    range.selectNodeContents(document.querySelector('.cm-placeholder'))
    return { line: document.querySelector('.cm-line').getBoundingClientRect(), text: range.getBoundingClientRect(), rows: new Set([...range.getClientRects()].map(rect => rect.top)).size }
  })
  const wide = await measure()
  expect(wide.line.width).toBeCloseTo(wide.text.width + 13, 0)
  expect(wide.rows).toBe(1)
  await page.addStyleTag({ content: '.chat__form { width: 200px; }' })
  const narrow = await measure()
  expect(narrow.rows).toBe(2)
  expect(narrow.line.height).toBeCloseTo(46.4, 1)
})

// Each at its card's floor: a phone's is 40px, any wider view's 24px.
for (const { width: viewport, room, budget, floor } of [
  { width: 390, room: 222, budget: 111, floor: 40 },
  { width: 700, room: 360, budget: 180, floor: 24 },
]) test(`attachments preserve the text column and height budget in a short ${viewport}px viewport`, async ({ page }) => {
  await page.setViewportSize({ width: viewport, height: 360 })
  const editor = await open(page)
  await page.evaluate(room => document.querySelector('.chat').style.setProperty('--composer-room', `${room}px`), room)
  for (const source of ['', 'A short draft', 'A longer draft with wrapped text. '.repeat(100)]) {
    await page.evaluate(value => window.composerFixture.replace(value), source)
    await expect.poll(() => text(page)).toBe(source)
    const width = await editor.evaluate(element => element.getBoundingClientRect().width)
    await page.evaluate(() => window.composerFixture.attachments([{ id: 'sample', name: 'sample.txt', status: 'ready', mime_type: 'text/plain' }]))
    await expect(page.getByRole('button', { name: 'Remove sample.txt' })).toBeVisible()
    await expect.poll(() => editor.evaluate(element => element.getBoundingClientRect().width)).toBe(width)
    const layout = await page.locator('.chat__pill').evaluate(pill => {
      const box = selector => pill.querySelector(selector).getBoundingClientRect()
      return { height: pill.getBoundingClientRect().height, textRight: box('.chat__markdown-input').right,
        actionLeft: box('.chat__input-actions').left, trayBottom: box('.chat__attach-tray').bottom,
        textTop: box('.chat__input-line').top }
    })
    expect(layout.height).toBeLessThanOrEqual(budget + 1)
    expect(layout.textRight).toBeLessThan(layout.actionLeft)
    expect(layout.trayBottom).toBeLessThanOrEqual(layout.textTop)
    expect(await text(page)).toBe(source)
    // Even at its floor the card keeps its one-line name, and an upload
    // spinner leads that line instead of covering it.
    for (const status of ['ready', 'uploading']) {
      await page.evaluate(status => window.composerFixture.attachments([{ id: 'sample', name: 'sample.txt', status, mime_type: 'text/plain' }]), status)
      await expect.poll(() => page.locator('.chat__attach-card--file').evaluate((card, floor) => {
        const box = element => element?.getBoundingClientRect()
        const name = box(card.querySelector('.chat__attach-card-name'))
        const spin = box(card.querySelector('.chat__attach-card-spin'))
        return card.getBoundingClientRect().height === floor && name.width > 0 && name.height > 0
          && name.right <= box(card.querySelector('.chat__attach-card-remove')).left
          && (!spin || spin.right <= name.left)
      }, floor)).toBe(true)
    }
    await page.getByRole('button', { name: 'Remove sample.txt' }).click()
    await expect(page.locator('.chat__attach-tray')).toHaveCount(0)
    expect(await text(page)).toBe(source)
  }
})

// The caret sits at the end of the text, so it is in view exactly when the
// editor's own scroller is at its bottom.
const caretInView = page => page.locator('.chat__markdown-input .cm-scroller').evaluate(scroller => (
  scroller.scrollHeight > scroller.clientHeight
  && scroller.scrollTop >= scroller.scrollHeight - scroller.clientHeight - 6
))

test('the caret at the end stays in view when the box shrinks or a draft is restored', async ({ page }) => {
  await page.setViewportSize({ width: 412, height: 915 })
  await open(page)
  await page.keyboard.insertText('One line of a long draft.\n'.repeat(30))
  await expect.poll(() => caretInView(page)).toBe(true)
  // The keyboard opening halves the room under the caret.
  await page.evaluate(() => document.querySelector('.chat').style.setProperty('--composer-room', '300px'))
  await expect.poll(() => caretInView(page)).toBe(true)

  // A draft restored from outside (returning to the chat) shows its end,
  // where the caret is, not the top of the text.
  await page.locator('.chat__markdown-input .cm-content').evaluate(element => element.blur())
  await page.evaluate(() => window.composerFixture.replace('A restored line of the draft.\n'.repeat(40) + 'the end'))
  await expect.poll(() => text(page)).toMatch(/the end$/)
  await expect.poll(() => caretInView(page)).toBe(true)

  // A scroll the owner made to reread earlier text is not undone by a resize.
  const scroller = page.locator('.chat__markdown-input .cm-scroller')
  const height = await scroller.evaluate(element => element.clientHeight)
  // Both changes happen before the browser delivers scroll/resize callbacks.
  await page.evaluate(() => {
    document.querySelector('.cm-scroller').scrollTop = 0
    document.querySelector('.chat').style.setProperty('--composer-room', '400px')
  })
  await expect.poll(() => scroller.evaluate(element => element.clientHeight)).not.toBe(height)
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
  expect(await scroller.evaluate(element => element.scrollTop)).toBe(0)
})

test('a reader scroll is not undone by a caret reveal already queued for that frame', async ({ page }) => {
  await page.setViewportSize({ width: 412, height: 915 })
  await open(page)
  await page.evaluate(() => window.composerFixture.replace('A restored line of the draft.\n'.repeat(40) + 'the end'))
  await expect.poll(() => caretInView(page)).toBe(true)
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
  // The content grows while the caret is followed, so the composer queues a
  // reveal for the next frame. In that same frame, before the reveal runs, the
  // reader scrolls to the top and the box shrinks. This observer is created
  // after the composer's, so it runs after the reveal was queued.
  await page.evaluate(() => new Promise(resolve => {
    const content = document.querySelector('.cm-content')
    const observer = new ResizeObserver(() => {
      observer.disconnect()
      document.querySelector('.cm-scroller').scrollTop = 0
      document.querySelector('.chat').style.setProperty('--composer-room', '400px')
      resolve()
    })
    observer.observe(content)
    content.style.minHeight = `${content.offsetHeight + 20}px`
  }))
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
  expect(await page.locator('.chat__markdown-input .cm-scroller').evaluate(element => element.scrollTop)).toBe(0)
})

test('a reader scroll down past a near-top caret survives a same-frame shrink', async ({ page }) => {
  await page.setViewportSize({ width: 412, height: 915 })
  await open(page)
  await page.keyboard.insertText('One line of a long draft.\n'.repeat(100))
  // Move the caret to the first line the way a reader does. A keyboard jump
  // to the document start carries CodeMirror's own scrollIntoView, computed
  // from its height map, so the scroller reliably lands at the top with line
  // one in view. (A bare programmatic select to an off-screen position has no
  // rendered coordinates for the reveal to act on; that path is covered by the
  // far-from-view test below, which stays within the measured render margin.)
  await page.keyboard.press('Control+Home')
  const scroller = page.locator('.chat__markdown-input .cm-scroller')
  await expect.poll(() => scroller.evaluate(element => element.scrollTop)).toBeLessThan(10)
  const height = await scroller.evaluate(element => element.clientHeight)
  // The reader scrolls down past that caret to reread later lines while the
  // keyboard opens, both before the browser delivers scroll/resize callbacks.
  await page.evaluate(() => {
    document.querySelector('.cm-scroller').scrollTop = 450
    document.querySelector('.chat').style.setProperty('--composer-room', '300px')
  })
  await expect.poll(() => scroller.evaluate(element => element.clientHeight)).not.toBe(height)
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
  // The resize must not yank the reader back up to the caret at the top.
  expect(await scroller.evaluate(element => element.scrollTop)).toBeGreaterThan(400)
})

test('a caret placed far from the lines in view is scrolled into view', async ({ page }) => {
  // The far jump only holds at some editor widths, because CodeMirror's scroll
  // anchoring can undo it. The full-width composer on a 375px phone is one.
  await page.setViewportSize({ width: 375, height: 915 })
  await open(page, { query: '?shell=1' })
  const lines = Array.from({ length: 400 }, (_, index) => `Line ${index + 1} of a very long draft.`)
  await page.evaluate(value => window.composerFixture.replace(value), lines.join('\n'))
  await expect.poll(() => caretInView(page)).toBe(true)
  // Initial CodeMirror coordinates can precede its long-document geometry.
  // The caret must remain at the bottom after that measurement settles.
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
  expect(await caretInView(page)).toBe(true)
  // A caret placed from outside, far above the lines in view.
  await page.locator('.chat__markdown-input .cm-content').evaluate(element => element.blur())
  const offset = lines.slice(0, 199).join('\n').length + 1
  await select(page, offset)
  await expect.poll(() => page.locator('.chat__markdown-input .cm-scroller').evaluate(scroller => {
    const line = [...scroller.querySelectorAll('.cm-line')].find(element => element.textContent === 'Line 200 of a very long draft.')
    if (!line) return false
    const box = scroller.getBoundingClientRect(), rect = line.getBoundingClientRect()
    const middle = (rect.top + rect.bottom) / 2
    return middle > box.top && middle < box.bottom
  })).toBe(true)
})

// A phone with the keyboard up leaves the chat ~470px. Half of that, minus a
// full 96px card, used to leave the owner ~4 lines of their own message. A
// phone's composer may take two thirds instead, and its card stays 72px.
for (const { width, budget } of [{ width: 412, budget: 316 }, { width: 1280, budget: 237 }]) {
  test(`attached drafts show six complete lines and readable filenames at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 520 })
    await open(page)
    await page.evaluate(() => document.querySelector('.chat').style.setProperty('--composer-room', '474px'))
    await page.evaluate(() => window.composerFixture.replace(
      Array.from({ length: 10 }, (_, index) => `Draft line ${index + 1}`).join('\n')
    ))
    await page.evaluate(() => window.composerFixture.attachments([
      { id: 'one', name: 'first-notes.txt', status: 'ready', mime_type: 'text/plain' },
      { id: 'two', name: 'second-notes.txt', status: 'ready', mime_type: 'text/plain' },
    ]))
    await expect(page.getByRole('button', { name: 'Remove second-notes.txt' })).toBeVisible()
    const layout = await page.locator('.chat__pill').evaluate(pill => {
      const scroller = pill.querySelector('.cm-scroller')
      scroller.scrollTop = 0
      const lines = [...pill.querySelectorAll('.cm-line')]
      const lineBox = index => {
        const range = document.createRange()
        range.selectNodeContents(lines[index])
        return range.getBoundingClientRect()
      }
      return {
        pillHeight: pill.getBoundingClientRect().height,
        cardHeight: pill.querySelector('.chat__attach-card').getBoundingClientRect().height,
        filenameReadable: [...pill.querySelectorAll('.chat__attach-card--file')].every(card => {
          const name = card.querySelector('.chat__attach-card-name')
          const remove = card.querySelector('.chat__attach-card-remove')
          const box = name.getBoundingClientRect()
          return getComputedStyle(name).display !== 'none'
            && box.height > 0
            && box.right <= remove.getBoundingClientRect().left - 2
            && name.scrollWidth <= name.clientWidth + 1
        }),
        scrollerTop: scroller.getBoundingClientRect().top,
        scrollerBottom: scroller.getBoundingClientRect().bottom,
        firstTop: lineBox(0).top,
        sixthBottom: lineBox(5).bottom,
      }
    })
    expect(layout.firstTop).toBeGreaterThanOrEqual(layout.scrollerTop - 1)
    expect(layout.sixthBottom).toBeLessThanOrEqual(layout.scrollerBottom + 1)
    if (width === 412) expect(layout.cardHeight).toBe(72)
    else expect(layout.cardHeight).toBeGreaterThan(24)
    expect(layout.filenameReadable).toBe(true)
    expect(layout.pillHeight).toBeLessThanOrEqual(budget + 1)
  })
}

test('the Slash commands entry opens the menu over a draft and puts the command in front of it', async ({ page }) => {
  await page.setViewportSize({ width: 412, height: 915 })
  await open(page)
  // In the app the composer sits at the bottom of the chat pane, and the menu
  // rises above it inside that pane.
  await page.evaluate(() => {
    Object.assign(document.querySelector('.chat').style, {
      height: '860px', display: 'flex', flexDirection: 'column', justifyContent: 'flex-end',
    })
  })
  // Empty box: the entry starts a command, as typing "/" does.
  await page.evaluate(() => window.composerFixture.slashCommands())
  await expect(page.getByRole('listbox', { name: 'Commands' })).toBeVisible()
  await expect.poll(() => text(page)).toBe('/')
  await replaceDraft(page, '')

  // With a draft the draft is never replaced; the chosen command leads it.
  await page.keyboard.insertText('keep working on this')
  await page.evaluate(() => window.composerFixture.slashCommands())
  const menu = page.getByRole('listbox', { name: 'Commands' })
  await expect(menu).toBeVisible()
  await expect(menu.getByRole('option')).toHaveCount(5)
  // /context takes no text, so it cannot lead the draft.
  const context = menu.getByRole('option', { name: /\/context/ })
  await expect(context).toContainText('can’t lead this draft')
  await expect(context).toHaveAttribute('aria-disabled', 'true')
  await menu.getByRole('option', { name: /\/goal/ }).click()
  await expect.poll(() => text(page)).toBe('/goal keep working on this')
  await expect(menu).toHaveCount(0)

  // A draft that already leads with a command keeps it alone, with no second
  // command put in front.
  await page.evaluate(() => window.composerFixture.slashCommands())
  await expect(menu).toHaveCount(0)
  await expect.poll(() => text(page)).toBe('/goal keep working on this')

  // Any edit closes the menu without touching the draft.
  await replaceDraft(page, 'another draft')
  await page.evaluate(() => window.composerFixture.slashCommands())
  await expect(menu).toBeVisible()
  await page.keyboard.insertText('!')
  await expect(menu).toHaveCount(0)
  await expect.poll(() => text(page)).toBe('another draft!')
  // Undoing that edit back to the same text does not bring the menu back.
  await page.keyboard.press('Backspace')
  await expect.poll(() => text(page)).toBe('another draft')
  await expect(menu).toHaveCount(0)

  // Sending forgets the menu: the same text put back later (a recall or a
  // failed send restored) sends as written, with no command put in front.
  await replaceDraft(page, 'fix the bug')
  await page.evaluate(() => window.composerFixture.slashCommands())
  await expect(menu).toBeVisible()
  await page.getByRole('button', { name: 'Send', exact: true }).click()
  await expect.poll(() => text(page)).toBe('')
  await replaceDraft(page, 'fix the bug')
  await expect(menu).toHaveCount(0)
  await page.keyboard.press('Enter')
  await expect.poll(() => page.evaluate(() => window.composerFixture.submissions.slice(-2)))
    .toEqual(['fix the bug', 'fix the bug'])

  // Leading space doesn't hide a command the draft already starts with.
  await replaceDraft(page, ' /compact keep the plan')
  await page.evaluate(() => window.composerFixture.slashCommands())
  await expect(menu).toHaveCount(0)
  await expect.poll(() => text(page)).toBe(' /compact keep the plan')

  // Commands are matched in exact case: `/Goal` is text, so a command can
  // still lead it.
  await replaceDraft(page, '/Goal is a word here')
  await page.evaluate(() => window.composerFixture.slashCommands())
  await expect(menu).toBeVisible()
  await menu.getByRole('option', { name: /\/btw/ }).click()
  await expect.poll(() => text(page)).toBe('/btw /Goal is a word here')
})
