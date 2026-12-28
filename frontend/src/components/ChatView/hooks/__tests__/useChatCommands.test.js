/* A typed chat command runs here instead of being sent, and never loses the typed text. */
import test from 'node:test'
import assert from 'node:assert/strict'
import { persistComposerDraft } from '../../composerDraft.js'
import useChatCommands from '../useChatCommands.js'
import { renderHook } from './react-hook-shim.mjs'

const flush = async () => { for (let i = 0; i < 20; i++) await Promise.resolve() }
const deferred = () => {
  let resolve, reject
  const promise = new Promise((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}

let nextChat = 0

function setup(t, overrides = {}) {
  const calls = []
  const newChats = []
  const props = {
    chatId: `commands-${++nextChat}`,
    chatInfo: { provider: 'claude', project: { id: 7 }, effective: { model: 'opus', effort: 'high' } },
    provisionalNewChat: false,
    onNewChatCommand: request => {
      const pending = deferred()
      newChats.push({ request, ...pending })
      return pending.promise
    },
    runCompactCommand: (argument, composed) => calls.push(['compact', argument, composed]),
    sideQuestions: { sideQuestion: null, ask: question => calls.push(['ask', question]) },
    setSendFailure: failure => calls.push(['failure', failure]),
    setComposerInput: text => calls.push(['input', text]),
    inputValueRef: { current: '' },
    openContextPanel: () => calls.push(['context']),
    ...overrides,
  }
  const hook = renderHook(useChatCommands, props)
  t.after(() => hook.unmount())
  const dispatch = composed => hook.result.current.dispatchMobiusChatCommand(composed)
  return { hook, props, calls, newChats, dispatch }
}

test('ordinary text is left to be sent', t => {
  const { calls, dispatch } = setup(t)
  assert.equal(dispatch('hello there'), false)
  assert.equal(dispatch('/data/apps/x is broken'), false)
  assert.deepEqual(calls, [])
})

test('a provider that cannot run the command refuses it and keeps the text', t => {
  const { calls, dispatch } = setup(t, {
    chatInfo: { provider: 'mobius' },
  })
  assert.equal(dispatch('/btw what runs?'), true)
  assert.equal(calls.length, 1)
  assert.equal(calls[0][0], 'failure')
  assert.match(calls[0][1], /‘\/btw’ isn’t available here\. Available in Claude or Codex chats\. Your message stays in the box\./)
})

test('/context with text after it is refused rather than dropping the words', t => {
  const { calls, dispatch } = setup(t)
  assert.equal(dispatch('/context please'), true)
  assert.deepEqual(calls, [['failure', '‘/context’ takes no text after it. Your message stays in the box.']])
})

test('/compact hands its guidance and the typed text to compaction', t => {
  const { calls, dispatch } = setup(t)
  assert.equal(dispatch('/compact keep the API notes'), true)
  assert.deepEqual(calls, [['compact', 'keep the API notes', '/compact keep the API notes']])
})

test('/context clears the box and opens the context panel', t => {
  const { calls, dispatch } = setup(t)
  assert.equal(dispatch('/context'), true)
  assert.deepEqual(calls, [['input', ''], ['context']])
})

test('/new asks for a chat in the same project and model, once per Enter', async t => {
  const { props, calls, newChats, dispatch } = setup(t)
  props.inputValueRef.current = '/new draft the plan'
  assert.equal(dispatch('/new draft the plan'), true)
  assert.equal(dispatch('/new draft the plan'), true)
  assert.equal(newChats.length, 1, 'a second Enter while the chat is being made starts nothing')
  assert.deepEqual(newChats[0].request, {
    projectId: 7,
    settings: {
      provider: 'claude',
      installation: undefined,
      agentSettings: { model: 'opus', effort: 'high' },
    },
    firstMessage: 'draft the plan',
  })
  assert.deepEqual(calls, [['failure', null]])
  newChats[0].resolve(true)
  await flush()
  assert.deepEqual(calls, [['failure', null], ['input', '']], 'the command leaves the box once the chat exists')
  assert.equal(dispatch('/new'), true)
  assert.equal(newChats.length, 2, 'the latch is released after the chat is made')
})

test('/new and /clear stay in the project of a chat that does not exist yet', t => {
  for (const command of ['/new', '/clear']) {
    const { newChats, dispatch } = setup(t, { chatInfo: null, provisionalNewChat: true, projectId: 7 })
    dispatch(`${command} plan the beds`)
    assert.deepEqual(newChats[0].request, { projectId: 7, settings: null, firstMessage: 'plan the beds' }, command)
  }
})

test('/new without a model sends no settings, and a failed start keeps the box', async t => {
  const { props, calls, newChats, dispatch } = setup(t, { chatInfo: { project: null } })
  props.inputValueRef.current = '/clear'
  dispatch('/clear')
  assert.deepEqual(newChats[0].request, { projectId: null, settings: null, firstMessage: '' })
  newChats[0].resolve(false)
  await flush()
  assert.deepEqual(calls, [['failure', null]])
})

test('/new keeps whatever was typed after the submit', async t => {
  const { props, calls, newChats, dispatch } = setup(t)
  props.inputValueRef.current = '/new'
  dispatch('/new')
  props.inputValueRef.current = '/new and more'
  newChats[0].resolve(true)
  await flush()
  assert.deepEqual(calls, [['failure', null]], 'different text in the box stays')

  props.inputValueRef.current = '/new'
  dispatch('/new')
  // The same text typed again is still a newer draft.
  persistComposerDraft(props.chatId, '/new')
  newChats[1].resolve(true)
  await flush()
  assert.deepEqual(calls, [['failure', null], ['failure', null]], 'a draft saved since the submit stays')
})

test('/new outside Möbius says where it works', t => {
  const { calls, dispatch } = setup(t, { onNewChatCommand: undefined })
  assert.equal(dispatch('/new'), true)
  assert.deepEqual(calls, [['failure', 'Open this chat in Möbius to start a new chat from it.']])
})

test('/btw asks the side question and clears the box', t => {
  const { calls, dispatch } = setup(t)
  assert.equal(dispatch('/btw what runs?'), true)
  assert.deepEqual(calls, [['failure', null], ['input', ''], ['ask', 'what runs?']])
})

test('/btw refuses to ask when it cannot, keeping the typed text', t => {
  const cases = [
    [{}, '/btw', 'Type a question after /btw.'],
    [{ provisionalNewChat: true }, '/btw why?',
      'This chat has nothing to answer from yet. Ask again after its first reply.'],
    [{ sideQuestions: { sideQuestion: { status: 'asking' }, ask: () => assert.fail('asked') } }, '/btw why?',
      'A side question is already being answered. Close it to ask another.'],
    [{ sideQuestions: { sideQuestion: { status: 'adding' }, ask: () => assert.fail('asked') } }, '/btw why?',
      'The previous answer is still being added to the chat. One moment.'],
  ]
  for (const [overrides, typed, failure] of cases) {
    const { calls, dispatch } = setup(t, overrides)
    assert.equal(dispatch(typed), true)
    assert.deepEqual(calls, [['failure', failure]], typed)
  }
})

test('a command reads the latest render, not the first', t => {
  const { hook, props, calls, dispatch } = setup(t)
  hook.rerender({ ...props, chatInfo: { provider: 'mobius' } })
  dispatch('/btw why?')
  assert.match(calls[0][1], /isn’t available here/)
})
