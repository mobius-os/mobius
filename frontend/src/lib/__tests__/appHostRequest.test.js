import test from 'node:test'
import assert from 'node:assert/strict'

import { appHostRequest } from '../appHostRequest.js'

test('app host requests expose only the reviewed navigation contract', () => {
  assert.deepEqual(appHostRequest({
    type: 'moebius:new-chat', draft: 'hello', autoSend: 1, secret: 'drop-me',
  }), {
    type: 'moebius:new-chat', draft: 'hello',
  })
  assert.deepEqual(appHostRequest({
    type: 'moebius:open-app', appId: 'atlas', intent: 'setup', extra: true,
  }), {
    type: 'moebius:open-app', appId: 'atlas', intent: 'setup',
  })
  assert.equal(appHostRequest({ type: 'moebius:open-chat', chatId: '' }), null)
  assert.equal(appHostRequest({ type: 'unexpected', appId: 1 }), null)
})

test('an app cannot open a chat whose id is not one path segment', () => {
  // The id is later fetched as /api/chats/<id>; `../` would reach app storage.
  const chatId = 'x/media/a/../../../../storage/apps/7/fake-chat.json?'
  assert.equal(appHostRequest({ type: 'moebius:open-chat', chatId }), null)
  assert.equal(appHostRequest({
    type: 'moebius:open-existing-chat', chatId, requestId: 'open-chat:abc:1',
  }), null)
  assert.equal(appHostRequest({ type: 'moebius:open-chat', chatId: 'a b' }), null)
  assert.equal(appHostRequest({ type: 'moebius:open-chat', chatId: 'chat-1' })?.chatId, 'chat-1')
})

test('project host requests retain only the correlated, bounded contract', () => {
  assert.deepEqual(appHostRequest({
    type: 'moebius:projects',
    requestId: 'projects:abc:1',
    action: 'create',
    templateId: 'webstudio:web-app',
    name: '  My site  ',
    ownerToken: 'nope',
  }), {
    type: 'moebius:projects',
    requestId: 'projects:abc:1',
    action: 'create',
    projectId: '',
    templateId: 'webstudio:web-app',
    name: 'My site',
  })
  assert.equal(appHostRequest({
    type: 'moebius:projects', requestId: 'bad', action: 'list',
  }), null)
  assert.equal(appHostRequest({
    type: 'moebius:projects', requestId: 'projects:abc:2', action: 'delete',
  }), null)
  assert.equal(appHostRequest({
    type: 'moebius:projects', requestId: 'projects:abc:3', action: 'migrate',
  }), null)
})

test('chat controls retain only a correlated status or stop request', () => {
  assert.deepEqual(appHostRequest({
    type: 'moebius:chat-control',
    requestId: 'chat-control:abc:1',
    action: 'stop',
    chatId: ' chat-123 ',
    ownerToken: 'nope',
  }), {
    type: 'moebius:chat-control',
    requestId: 'chat-control:abc:1',
    action: 'stop',
    chatId: 'chat-123',
  })
  assert.equal(appHostRequest({
    type: 'moebius:chat-control', requestId: 'bad', action: 'status', chatId: '1',
  }), null)
  assert.equal(appHostRequest({
    type: 'moebius:chat-control', requestId: 'chat-control:abc:2', action: 'delete', chatId: '1',
  }), null)
})

test('open-chat accepts only navigation to Changes, never a preparation or send command', () => {
  assert.deepEqual(appHostRequest({type:'moebius:open-chat',chatId:'source',view:'changes',draft:'existing feedback',autoSend:true,prepare:true}), {
    type:'moebius:open-chat',chatId:'source',view:'changes',draft:'existing feedback',
  })
  assert.deepEqual(appHostRequest({type:'moebius:open-chat',chatId:'source',view:'prepare'}), {
    type:'moebius:open-chat',chatId:'source',draft:'',
  })
})

test('open-chat keeps a read-only preview only when nothing needs the full chat', () => {
  assert.deepEqual(appHostRequest({ type: 'moebius:open-chat', chatId: 'resolver', preview: true }), {
    type: 'moebius:open-chat', chatId: 'resolver', preview: true, draft: '',
  })
  assert.equal(appHostRequest({ type: 'moebius:open-chat', chatId: 'resolver', preview: 'yes' }).preview, undefined)
  assert.equal(appHostRequest({ type: 'moebius:open-chat', chatId: 'resolver', preview: true, draft: 'note' }).preview, undefined)
  assert.equal(appHostRequest({ type: 'moebius:open-chat', chatId: 'resolver', preview: true, view: 'changes' }).preview, undefined)
  assert.equal(appHostRequest({
    type: 'moebius:open-existing-chat', chatId: 'resolver', requestId: 'open-chat:abc:1', preview: true,
  }).preview, true)
})

test('source import requests retain only the bounded source identity, never a chosen import kind', () => {
  const result = appHostRequest({ type: 'moebius:projects', requestId: 'projects:abc:1', action: 'import-source', sourceId: 'a'.repeat(200), kind: 'app', token: 'secret' })
  assert.equal(result.sourceId.length, 128)
  assert.equal(result.kind, undefined)
  assert.equal(result.token, undefined)
  assert.equal(appHostRequest({ type: 'moebius:projects', requestId: 'projects:abc:2', action: 'import-sources' }).action, 'import-sources')
})

test('an app new-chat request never asks the host to submit its text', () => {
  // The owner's composer Send is the only approval of app-chosen text; no
  // frame flag, click, or activation signal turns the draft into a sent turn.
  assert.deepEqual(appHostRequest({
    type: 'moebius:new-chat', draft: 'run this', autoSend: true,
  }), { type: 'moebius:new-chat', draft: 'run this' })
})

test('open-existing-chat needs a correlated request and drops every other field', () => {
  const base = { type: 'moebius:open-existing-chat', chatId: 'source', draft: 'App draft' }
  for (const requestId of [undefined, 1, 'bad', 'open-chat:a:b\n', 'projects:a:b']) {
    assert.equal(appHostRequest({ ...base, requestId }), null)
  }
  assert.deepEqual(appHostRequest({ ...base, requestId: 'open-chat:a:b', autoSend: true, action: 'resume' }), {
    type: 'moebius:open-chat', chatId: 'source', requireExisting: true, requestId: 'open-chat:a:b', draft: 'App draft',
  })
  assert.deepEqual(appHostRequest({ type: 'moebius:open-chat', chatId: 'source', requireExisting: true, requestId: 'open-chat:a:b' }), {
    type: 'moebius:open-chat', chatId: 'source', draft: '',
  }, 'only the distinct wire type is strict')
})
