/* One-tap message copy: messageCopyText owns what "copy this message" means,
 * MessageCopyButton is a plain tap target on the shared clipboard helper, and
 * MessageMetaRow keeps copy beside the timestamp behind the row's existing
 * tap-to-reveal interaction. Native long-press selection must stay untouched
 * (chatUiPolish.test locks the no-interception side). */
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { messageCopyText } from '../messageCopy.js'

const copyButton = readFileSync(new URL('../MessageCopyButton.jsx', import.meta.url), 'utf8')
const metaRow = readFileSync(new URL('../MessageMetaRow.jsx', import.meta.url), 'utf8')
const chatView = readFileSync(new URL('../ChatView.jsx', import.meta.url), 'utf8')

/** ChatView.css read as rules: each rule's selectors (whitespace-normalized,
 *  split at top-level commas), its enclosing @media condition, and its
 *  declarations. Lets a test ask what a selector declares without depending
 *  on the stylesheet's formatting or comments. */
function cssRules(source) {
  const rules = []
  const walk = (body, media) => {
    let at = 0
    for (;;) {
      const open = body.indexOf('{', at)
      if (open < 0) return
      let depth = 1
      let close = open + 1
      while (depth > 0 && close < body.length) {
        if (body[close] === '{') depth += 1
        else if (body[close] === '}') depth -= 1
        close += 1
      }
      const head = body.slice(at, open).replace(/\s+/g, ' ').trim()
      const inner = body.slice(open + 1, close - 1)
      if (head.startsWith('@media')) walk(inner, head.slice('@media'.length).trim())
      else if (!head.startsWith('@')) {
        rules.push({
          media,
          selectors: head.split(/,(?![^(]*\))/).map(selector => selector.trim()),
          declarations: Object.fromEntries(inner.split(';').map(line => line.split(':'))
            .filter(parts => parts.length > 1)
            .map(([name, ...value]) => [name.trim(), value.join(':').replace(/\s+/g, ' ').trim()])),
        })
      }
      at = close
    }
  }
  walk(source.replace(/\/\*[\s\S]*?\*\//g, ''), null)
  return rules
}
const chatRules = cssRules(readFileSync(new URL('../ChatView.css', import.meta.url), 'utf8'))
/** What `selector` declares, outside any @media or within the one whose
 *  condition includes `media`. */
const declared = (selector, media = null) => Object.assign({}, ...chatRules
  .filter(rule => rule.selectors.includes(selector)
    && (media ? rule.media?.includes(media) : rule.media == null))
  .map(rule => rule.declarations))

test('messageCopyText joins prose blocks and skips activity chrome', () => {
  const msg = {
    role: 'assistant',
    blocks: [
      { type: 'thinking', content: 'private reasoning' },
      { type: 'text', content: 'First paragraph.' },
      { type: 'tool', name: 'Bash', output: 'noise' },
      { type: 'text', content: 'Second paragraph.' },
      { type: 'question', questions: [] },
    ],
  }
  assert.equal(messageCopyText(msg), 'First paragraph.\n\nSecond paragraph.')
})

test('messageCopyText strips hidden augmentation from user messages', () => {
  const msg = {
    role: 'user',
    content: 'hello <agent_experience>injected</agent_experience> world',
  }
  assert.equal(messageCopyText(msg), 'hello\n\nworld')
})

test('messageCopyText falls back to plain content; system rows copy nothing', () => {
  assert.equal(messageCopyText({ role: 'assistant', content: 'plain' }), 'plain')
  assert.equal(messageCopyText({ role: 'assistant', kind: 'compaction', content: 'x' }), '')
  assert.equal(messageCopyText({ role: 'assistant', kind: 'auto_continuation', content: 'x' }), '')
  assert.equal(messageCopyText({ role: 'assistant', kind: 'continuation', content: 'x' }), '')
  assert.equal(messageCopyText({ role: 'assistant', blocks: [{ type: 'tool' }] }), '')
})

test('the copy button is a plain tap target on the shared clipboard helper', () => {
  assert.match(copyButton, /writeClipboard\(payload\)/,
    'reuse the shared clipboard writer (API + textarea fallback), not a bespoke path')
  assert.match(copyButton, /stopPropagation/,
    'a copy tap must not double as the user-row timestamp toggle')
  assert.doesNotMatch(copyButton, /onPointerDown|onTouchStart|onContextMenu/,
    'the copy affordance must never intercept press/hold — native selection stays intact')
})

test('sent rows copy their own text; a reply copies only from its one end row', () => {
  // Per-row assistant copy (#1290) scattered buttons through every turn and
  // was reverted (#1342). Replies own a single action row instead
  // (replyFooter.test), so the transcript loop never derives assistant copy.
  // A sent row is a person's message or another person's agent's, not the
  // short notes that agent writes while it works: its answer says them again.
  assert.match(chatView, /const bubble = ownerUserMessage \|\| \(guestSideMessage && !note\)/)
  assert.match(chatView, /const copyText = bubble \? messageCopyText\(renderedMsg\) : ''/)
  const reply = readFileSync(new URL('../AssistantReply.jsx', import.meta.url), 'utf8')
  assert.equal(reply.split('<MessageMetaRow').length - 1, 1)
  assert.doesNotMatch(chatView, /speechText=|speechKey=|speechChatId=/)
  assert.doesNotMatch(chatView, /stopChatSpeech/)
})

test('each complete answer keeps its own footer reveal', () => {
  const css = readFileSync(new URL('../ChatView.css', import.meta.url), 'utf8')
  // Complete answers own one footer each; internal runs add none.
  assert.doesNotMatch(css, /\.chat__msg:hover > \.chat__msg-meta/,
    'owner messages keep their tap-only reveal')
  assert.doesNotMatch(metaRow, /alwaysVisible|pinned/,
    'the row only renders the visibility its owner decides')
  // Which replies hold a footer and in what state is replyFooters',
  // behaviour-tested in replyFooter.test.js.
  assert.match(chatView, /const tailTurnActive = turnActive && !hasUnloadedNewer/,
    'a window detached from the latest message shows no working footer at its last loaded row')
  assert.match(chatView, /const turnStarting = tailTurnActive \|\| questionPending/)
  assert.match(chatView, /useLayoutEffect\(\(\) => \{\s*if \(messageMetaTimerRef\.current\) clearTimeout\(messageMetaTimerRef\.current\)\s*messageMetaTimerRef\.current = null\s*setVisibleMessageMetaKey\(null\)\s*\}, \[chatId, turnActive, activeAssistantMessageId, streamAssistantMessageId\]\)/,
    'a new turn or assistant message clears an old tap reveal before paint')
  // One reading of which run is still writing serves both the footers and
  // each reply's streaming state.
  assert.match(chatView, /const runningRoot = tailTurnActive\s*\?\s*assistantReplyRoot\(\{ role: 'assistant', id: activeAssistantMessageId \|\| streamAssistantMessageId \}\)/)
  assert.match(chatView, /replyFooters\(\{[^}]*runningRoot/)
  assert.match(chatView, /const continuingRun = !!runningRoot && replyRoot === runningRoot/)
})

test('every row reads time, then Copy, then Branch; the reply footer appears on hover', () => {
  // The order time, Copy, Branch is rendered behaviour: replyFooter.test.js.
  assert.equal(declared('.chat__reply > .chat__msg-meta--start').visibility, 'inherit',
    'on every device the transparent footer stays focusable')
  for (const holder of ['.chat__reply-rows:has(:focus-visible) ~ .chat__msg-meta--start',
    '.chat__msg-meta--start:has(:focus-visible, ~ .app-extras-reply :focus-visible)']) {
    const focused = declared(holder)
    assert.deepEqual([focused.opacity, focused['pointer-events']], ['1', 'auto'],
      'keyboard focus in the reply or footer reveals it, whatever the pointer')
  }
  const hover = '.chat__reply:hover > .chat__msg-meta--start'
  assert.equal(declared(hover, '(pointer: fine)').opacity, '1', 'a fine pointer hovering the reply reveals it')
  assert.deepEqual(declared(hover), {}, 'hover alone, as on touch, does not')
  assert.match(chatView, /metaVisible=\{!!groupFooter && visibleMessageMetaKey === group\.rows\[0\]\.key\}/,
    'a tap reveals the footer for a moment, as on owner rows')
  const button = declared('.chat__msg-meta--start > :is(.chat__msg-copy, .chat__msg-branch):not(.chat__msg-copy--failed)')
  assert.deepEqual([button.width, button.height, button.padding], ['24px', '24px', '0'],
    'Copy and Branch are equal square buttons with centred icons')
  assert.match(chatView, /visible=\{visibleMessageMetaKey === dataKey\}/)

  const css = readFileSync(new URL('../ChatView.css', import.meta.url), 'utf8')
  assert.match(css, /\.chat__msg-meta \{[\s\S]*visibility: hidden;/)
  const revealRule = css.match(/\.chat__msg-meta--visible \{([^}]*)\}/)[1]
  assert.match(revealRule, /visibility: inherit;/,
    'a revealed row follows its view: forcing visible paints it over the app when the shell hides a mounted chat')
  const metaRule = css.match(/\.chat__msg-meta \{([^}]*)\}/)[1]
  const boxHeight = metaRule.match(/(?:^|\s)height: (\d+)px;/)?.[1]
  assert.ok(boxHeight, 'the row must use the message gap instead of centering controls in zero height')
  assert.match(metaRule, new RegExp(`margin-bottom: -${boxHeight}px;`),
    'the negative bottom margin cancels the whole box, so mounting the row never moves the transcript')
  assert.doesNotMatch(metaRule, /margin-top:/, 'no gap outside the cancelled box')
})

test('message metadata stays visible for five seconds', () => {
  assert.match(chatView, /const MESSAGE_META_VISIBLE_MS = 5000/)
  assert.match(chatView, /\}, MESSAGE_META_VISIBLE_MS\)/)
})

test('the revealed action uses the shared shell copy icon without visible text', () => {
  assert.match(copyButton, /import \{ Check, Copy \} from '@openai\/apps-sdk-ui\/components\/Icon'/)
  assert.match(copyButton, /<Copy width=\{14\} height=\{14\} aria-hidden="true" \/>/)
  assert.doesNotMatch(copyButton, />Copy<\/span>/)
})

test('a copy that fails says so instead of silently doing nothing', () => {
  assert.match(copyButton, /failed: 'Couldn’t copy'/)
  assert.match(copyButton, /setCopyState\(copied \? 'copied' : 'failed'\)/)
  assert.match(copyButton, /role="status" aria-live="polite"/,
    'the outcome is announced, like tool-output copy')
})

test('replies in one agent stretch sit as close as rows within a reply', () => {
  // An answered card, wait or helper result between two replies is hidden, so
  // the replies are adjacent; the conversation gap belongs between speakers.
  const css = readFileSync(new URL('../ChatView.css', import.meta.url), 'utf8')
  assert.equal(declared('.chat__list').gap, 'var(--chat-list-gap)')
  assert.equal(declared('.chat__list > .chat__reply + :is(.chat__reply, .chat__msg--pending-reply)')['margin-block-start'],
    'calc(8px - var(--chat-list-gap))', 'adjacent replies cancel the list gap down to 8px')
  // The Thinking row a new turn shows first sits where its reply will, so
  // the swap does not move the transcript.
  assert.match(chatView, /<li key="pending-reply" className="chat__msg chat__msg--assistant chat__msg--pending-reply">/)
  assert.match(css, /\.chat__reply-rows > \.chat__msg \+ \.chat__msg[^{]*\{\s*margin-top: 8px;/)
})
