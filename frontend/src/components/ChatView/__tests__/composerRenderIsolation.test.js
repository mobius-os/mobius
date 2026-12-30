import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'


const chatView = readFileSync(new URL('../ChatView.jsx', import.meta.url), 'utf8')
const composerOwner = readFileSync(
  new URL('../hooks/useComposerDraftState.js', import.meta.url),
  'utf8',
)
const activeSurface = readFileSync(
  new URL('../AssistantReply.jsx', import.meta.url),
  'utf8',
)

test('composer edits cannot recreate the active assistant payload', () => {
  assert.match(activeSurface, /export default part\('reply', memo\(AssistantReply\)\)/)
  assert.match(activeSurface, /const msg = useMemo\(/)
  assert.match(activeSurface, /streamItemsToAssistantPayload\(streamItems/)
  assert.match(chatView, /const Reply = footerPart === 'only' \? ReplyFooter : AssistantReply\n/)
  assert.match(
    chatView,
    /useMemo\(\(\) => deriveActiveAssistantSelection\(/,
  )
  assert.doesNotMatch(chatView, /const activeAssistantMsg\s*=/)
})

test('draft persistence has one state-boundary owner', () => {
  const callback = name => composerOwner.match(
    new RegExp(`const ${name} = useCallback\\([\\s\\S]*?\\n  \\}, \\[`),
  )?.[0] || ''
  assert.match(callback('persistDraft'), /persistComposerDraft\(/)
  assert.match(callback('setComposerInput'), /persistDraft\([\s\S]*showInput\(/)
  assert.match(callback('showInput'), /setInputState\(/)
  assert.doesNotMatch(
    composerOwner,
    /useEffect\(\(\) => \{\s*persistComposerDraft\(chatId, input,/,
  )
})
