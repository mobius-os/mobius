import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  AnsweredBlock, AsideTrace, CustomAnswerArea, OwnerRequestsPanel, SecretEntry, apiCalls, byClass, click, deliverAnswerFiles, editor, elements, fakeForm,
  option, renderHook, submit, text, tick, useOwnerAnswerFiles, PICKER_CLOSED_NOTE,
  dispatchOwnerRequests, ownerRequestsRecord, forgetOwnerRequestsRecords, forgetSharedFileStores,
} from './ownerCardHarness.js'
import { ownerBlockPresentation } from '../ownerRequests.js'

// The owner-requests block: the chat's open requests as one block in the
// conversation, where they were asked.
// The harness drives the real component's handlers (ownerCardHarness.js).

const tone = { id: 'r-tone', key: 'tone', kind: 'question', revision: 1, prompt: 'How formal?', options: [] }
const regions = {
  id: 'r-regions', key: 'regions', kind: 'question', revision: 1, prompt: 'Which regions?', multiple: true,
  options: [{ id: '0', label: 'EU' }, { id: '1', label: 'US' }],
}
const publish = {
  id: 'r-publish', key: 'publish', kind: 'approval', revision: 1, prompt: 'Publish the notes?', action_key: 'notes:publish',
  options: [{ id: '0', label: 'Publish' }, { id: '1', label: 'Not now' }],
}
const restart = { id: 'r-restart', key: 'restart', kind: 'restart', revision: 1, prompt: 'Restart Möbius now?', options: [] }
const secret = {
  id: 'r-secret', key: 'mail', kind: 'secret', revision: 1, prompt: 'Mail key', state: { status: 'pending' },
  secure_input: { title: 'Mail key', description: 'Goes to the mail connector.', fields: [{ name: 'api_key', label: 'API key', type: 'password' }] },
}

// The chat's presentation while its block steps aside, and while it is live.
const ASIDE = ownerBlockPresentation({ aside: true })
const LIVE = ownerBlockPresentation({})

// A panel whose server is a recorder: `sent` lists every answers body and
// `presses` every Restart now; `answer` decides each submission's outcome.
// `picks` lists every chooser the block opened, through the chat's real
// paperclip control (ownerAnswerFiles.jsx); `attachRef` is the chat's, kept
// across mounts as the chat view keeps it.
function mount(requests, { answer = () => ({ status: 'started' }), press = () => ({ status: 'restart_requested' }), attachRef = { current: null }, fresh = true } = {}) {
  // Each test is a fresh page unless it says otherwise: the chat's shared
  // record is read again from the saved drafts.
  if (fresh) { forgetOwnerRequestsRecords(); forgetSharedFileStores() }
  const sent = []
  const picks = []
  const chooser = renderHook(useOwnerAnswerFiles, { onUnplaced: () => {} })
  const attachControl = (target, options) => {
    const control = chooser.result.current.attachControl(target, options)
    if (!control.onClick) return control
    return { ...control, onClick: event => { picks.push(target); control.onClick(event) } }
  }
  const presses = []
  const rescued = []
  const draws = []
  const props = {
    chatId: 'panel-chat', requests,
    onSubmitAnswers: async body => { sent.push(structuredClone(body)); return answer(body) },
    onPressRestart: async entry => { presses.push(entry.id); return press(entry) },
    onRescue: rescue => rescued.push({ ...rescue, files: rescue.files.map(file => file.name) }),
    onDrawsChange: value => draws.push(value),
    attachControl,
    attachRef,
  }
  const panel = renderHook(OwnerRequestsPanel, props)
  return {
    panel, sent, presses, rescued, draws, picks, attachRef,
    tree: () => panel.result.current,
    show: next => { Object.assign(props, next); panel.rerender(props) },
  }
}
const type = (view, prompt, value) => editor(view.tree(), prompt).props.onChange(value)
const entryNode = (view, id) => elements(view.tree()).find(node => node.props?.['data-request-id'] === id)
// Restart now is the restart entry's one option; the shared Submit presses it.
const restartOption = view => option(view.tree(), 'Restart now')
const pressRestart = view => { click(restartOption(view)); click(submit(view.tree())) }

test('answering some leaves the rest answerable on the same panel, again and again', async () => {
  const view = mount([tone, regions, publish])
  try {
    type(view, 'How formal?', 'Casual')
    assert.equal(submit(view.tree()).props.children, 'Submit 1 of 3 answers')
    click(submit(view.tree()))
    await tick()
    assert.deepEqual(view.sent[0].answers, [{ request_id: 'r-tone', revision: 1, text: 'Casual' }])
    assert.deepEqual(view.sent[0].attachments, [])
    assert.ok(view.sent[0].cid)
    // The server's list no longer holds the answered request: its record,
    // committed with the response, stands where it was; the block draws the rest.
    view.show({ requests: [regions, publish] })
    assert.equal(entryNode(view, 'r-tone'), undefined, 'the block never draws it beside its record')
    click(option(view.tree(), 'US'))
    assert.equal(submit(view.tree()).props.children, 'Submit 1 of 2 answers')
    click(submit(view.tree()))
    await tick()
    assert.deepEqual(view.sent[1].answers, [{ request_id: 'r-regions', revision: 1, selected: ['1'] }])
    assert.notEqual(view.sent[1].cid, view.sent[0].cid)
    view.show({ requests: [publish] })
    click(option(view.tree(), 'Not now'))
    assert.equal(submit(view.tree()).props.children, 'Submit')
    click(submit(view.tree()))
    await tick()
    assert.equal(view.sent.length, 3)
    view.show({ requests: [] })
    assert.equal(view.tree(), null, 'every answer is its record now; the block draws nothing')
    assert.equal(view.draws.at(-1), false)
  } finally { view.panel.unmount() }
})

test('a typed reply stays in its box, read-only, while it is sent, and leaves the block once accepted', async () => {
  let release
  const ack = new Promise(resolve => { release = resolve })
  const view = mount([tone, regions], { answer: () => ack })
  try {
    type(view, 'How formal?', 'Casual, but precise')
    click(submit(view.tree()))
    const sending = editor(view.tree(), 'How formal?')
    assert.equal(sending.props.answered, true, 'read-only while it is sent')
    assert.equal(sending.props.value, 'Casual, but precise')
    assert.equal(submit(view.tree()).props.children, 'Submitting…')
    // The response's projection and its record land in one commit: the
    // block stops drawing the answer there, whatever the turn does.
    view.show({ requests: [regions] })
    release({ status: 'started' })
    await tick()
    assert.equal(entryNode(view, 'r-tone'), undefined, 'the record alone shows it')
    assert.ok(entryNode(view, 'r-regions'))
  } finally { view.panel.unmount() }
})

test('a reply typed on an approval is sent as text and never picks an option', async () => {
  const view = mount([publish])
  try {
    type(view, 'Publish the notes?', 'Publish')
    assert.equal(option(view.tree(), 'Publish').props['aria-checked'], false)
    click(submit(view.tree()))
    await tick()
    assert.deepEqual(view.sent[0].answers, [{ request_id: 'r-publish', revision: 1, text: 'Publish' }])
    assert.equal(option(view.tree(), 'Publish').props['aria-checked'], false, 'not shown as approved either')
  } finally { view.panel.unmount() }
})

// A pick and the owner's reply exclude each other on an approval, a restart
// and a one-choice question: a reply typed beside a pick never travels with
// it (on an approval it would grant it), and is never lost either.
const replyRow = (view, id) => byClass(entryNode(view, id), 'qcard__answer-row')[0]
const replyMark = (view, id) => byClass(replyRow(view, id), 'qcard__mark--num')[0]

test('on an approval, typing clears the pick, picking sets the reply aside, and only the pick is sent', async () => {
  const server = uploadServer()
  server.release()
  const view = mount([publish])
  try {
    click(option(view.tree(), 'Publish'))
    type(view, 'Publish the notes?', 'what does this mean?')
    assert.equal(option(view.tree(), 'Publish').props['aria-checked'], false, 'typing a reply clears the pick')
    assert.ok(replyRow(view, 'r-publish').props.className.includes('owner-requests__own--on'))
    editor(view.tree(), 'Publish the notes?').props.onPasteFiles([new File(['abc'], 'notes.txt', { type: 'text/plain' })])
    await tick(); await tick()
    click(option(view.tree(), 'Publish'))
    assert.equal(option(view.tree(), 'Publish').props['aria-checked'], true)
    const row = replyRow(view, 'r-publish')
    assert.ok(row.props.className.includes('owner-requests__own--aside'), 'the reply is set aside, shown muted')
    assert.ok(!row.props.className.includes('owner-requests__own--on'))
    assert.ok(!replyMark(view, 'r-publish').props.className.includes('active'), 'only the pick is marked as the answer')
    assert.equal(editor(view.tree(), 'Publish the notes?').props.value, 'what does this mean?', 'kept, not cleared')
    assert.match(editor(view.tree(), 'Publish the notes?').props.description, /Not sent/)
    assert.equal(submit(view.tree()).props.disabled, false)
    click(submit(view.tree()))
    await tick(); await tick()
    assert.deepEqual(view.sent[0].answers, [{ request_id: 'r-publish', revision: 1, selected: ['0'] }])
    assert.deepEqual(view.sent[0].attachments, [], 'the reply\'s files were not sent with the pick')
    assert.deepEqual(view.rescued, [{ text: 'what does this mean?', files: ['notes.txt'], focus: false }],
      'the reply set aside moves to the message box')
    assert.equal(editor(view.tree(), 'Publish the notes?').props.value, '', 'shown sent as what was sent')
    assert.deepEqual(filesOf(view, 'r-publish').props.files, [])
  } finally { view.panel.unmount(); server.restore() }
})

test('on a one-choice question a pick and a reply exclude each other; with several choices both are sent', async () => {
  const tier = {
    id: 'r-tier', key: 'tier', kind: 'question', revision: 1, prompt: 'Which tier?',
    options: [{ id: 'a', label: 'Basic' }, { id: 'b', label: 'Pro' }],
  }
  const view = mount([tier, regions])
  try {
    type(view, 'Which tier?', 'Enterprise')
    click(option(view.tree(), 'Pro'))
    assert.ok(replyRow(view, 'r-tier').props.className.includes('owner-requests__own--aside'))
    click(option(view.tree(), 'Pro'))
    assert.ok(replyRow(view, 'r-tier').props.className.includes('owner-requests__own--on'), 'unpicking takes the reply back')
    click(option(view.tree(), 'Basic'))
    type(view, 'Which tier?', 'Enterprise, please')
    assert.equal(option(view.tree(), 'Basic').props['aria-checked'], false, 'typing takes the answer back')
    click(option(view.tree(), 'EU'))
    type(view, 'Which regions?', 'and APAC')
    assert.equal(option(view.tree(), 'EU').props['aria-checked'], true, 'several choices keep their picks beside the reply')
    assert.ok(!replyRow(view, 'r-regions').props.className.includes('owner-requests__own--aside'))
    click(submit(view.tree()))
    await tick()
    assert.deepEqual(view.sent[0].answers, [
      { request_id: 'r-tier', revision: 1, text: 'Enterprise, please' },
      { request_id: 'r-regions', revision: 1, selected: ['0'], text: 'and APAC' },
    ])
    assert.deepEqual(view.rescued, [])
  } finally { view.panel.unmount() }
})

test('a reply set aside by a pick is still set aside after the panel goes away and comes back', () => {
  let view = mount([publish])
  try {
    type(view, 'Publish the notes?', 'why now?')
    click(option(view.tree(), 'Not now'))
    view.panel.unmount()
    view = mount([publish])
    assert.equal(option(view.tree(), 'Not now').props['aria-checked'], true)
    assert.equal(editor(view.tree(), 'Publish the notes?').props.value, 'why now?')
    assert.ok(replyRow(view, 'r-publish').props.className.includes('owner-requests__own--aside'))
  } finally { view.panel.unmount() }
})

test('Restart now picked beside a typed reply presses the restart alone; the reply moves to the message box', async () => {
  const view = mount([restart])
  try {
    type(view, 'Restart Möbius now?', 'after lunch?')
    click(restartOption(view))
    assert.ok(replyRow(view, 'r-restart').props.className.includes('owner-requests__own--aside'))
    click(submit(view.tree()))
    await tick(); await tick()
    assert.deepEqual(view.presses, ['r-restart'])
    assert.deepEqual(view.sent, [], 'nothing is sent as an answer')
    assert.deepEqual(view.rescued, [{ text: 'after lunch?', files: [], focus: false }])
  } finally { view.panel.unmount() }
})

test('a refusal as changed keeps every draft and says Updated', async () => {
  const refused = Object.assign(new Error('changed'), { status: 409, code: 'request_changed', detail: { code: 'request_changed', request_ids: ['r-publish'] } })
  let refuse = true
  const view = mount([tone, publish], { answer: () => { if (refuse) throw refused; return { status: 'started' } } })
  try {
    type(view, 'How formal?', 'Casual')
    click(option(view.tree(), 'Publish'))
    const button = submit(view.tree())
    click(button)
    await tick()
    assert.equal(editor(view.tree(), 'How formal?').props.value, 'Casual')
    assert.equal(editor(view.tree(), 'How formal?').props.answered, false, 'still editable')
    assert.equal(option(view.tree(), 'Publish').props['aria-checked'], true)
    assert.equal(entryNode(view, 'r-publish').props['data-state'], 'changed')
    assert.match(text(entryNode(view, 'r-publish')), /Updated/)
    assert.match(text(view.tree()), /Nothing was sent; your answers are kept/)
    assert.equal(submit(view.tree()).props.className, button.props.className, 'the button pressed stays put')
    // The fresh list shows the reworded approval: the kept draft is marked Updated.
    view.show({ requests: [tone, { ...publish, revision: 2, prompt: 'Publish the notes today?' }] })
    assert.match(text(entryNode(view, 'r-publish')), /Updated/)
    assert.equal(option(view.tree(), 'Publish').props['aria-checked'], false, 'a pick for the old wording is not an answer now')
    // No dead end: picked again, it is sent at the new wording's revision.
    refuse = false
    click(option(view.tree(), 'Publish'))
    click(submit(view.tree()))
    await tick(); await tick()
    const item = view.sent.at(-1).answers.find(answer => answer.request_id === 'r-publish')
    assert.equal(item.revision, 2)
  } finally { view.panel.unmount() }
})

test('a pressed Restart now still draws after the server stops listing it, so the reply footer stays below it', async () => {
  const view = mount([restart])
  try {
    assert.equal(view.draws.at(-1), true)
    pressRestart(view)
    await tick()
    // A press settles the request on the server; only this block still shows it.
    view.show({ requests: [] })
    assert.equal(entryNode(view, 'r-restart').props['data-state'], 'restart_requested')
    assert.equal(view.draws.at(-1), true, 'the held press is still drawn')
  } finally { view.panel.unmount() }
  assert.equal(view.draws.at(-1), false, 'an unmounted block draws nothing')
})

test('a pressed Restart now keeps the foot, reading Submitted, as its record does', async () => {
  const view = mount([restart])
  try {
    pressRestart(view)
    assert.equal(submit(view.tree())?.props.children, 'Submitted', 'pressing keeps the foot, as Submit does')
    await tick()
    for (const requests of [[restart], []]) {
      view.show({ requests })
      const foot = submit(view.tree())
      assert.equal(foot?.props.children, 'Submitted', 'the foot stays while the restart waits')
      assert.equal(foot.props.disabled, true)
    }
  } finally { view.panel.unmount() }
})

// Pressed beside a secure input, the press is the only thing sent: the foot
// reads Submitted alone, never beside a "Not now" with nothing to answer.
test('a Restart now pressed beside a secret leaves a foot that reads Submitted alone', async () => {
  const view = mount([restart, secret])
  view.show({ onMute: async () => ({}) })
  try {
    pressRestart(view)
    await tick()
    view.show({ requests: [secret] })
    assert.equal(submit(view.tree())?.props.children, 'Submitted')
    assert.equal(byClass(view.tree(), 'owner-requests__mute').length, 0, 'no Not now: nothing answerable remains')
  } finally { view.panel.unmount() }
})

test('a block with nothing to draw says so', () => {
  const view = mount([])
  try {
    assert.equal(view.tree(), null)
    assert.equal(view.draws.at(-1), false)
  } finally { view.panel.unmount() }
})

test('Restart now and a secret stay usable after a partial answer', async () => {
  const view = mount([tone, restart, secret])
  try {
    type(view, 'How formal?', 'Casual')
    assert.equal(submit(view.tree()).props.children, 'Submit 1 of 2 answers', 'a secret acts on its own')
    click(submit(view.tree()))
    await tick()
    view.show({ requests: [restart, secret] })
    assert.equal(restartOption(view).props['aria-disabled'], undefined)
    const secretEntry = elements(view.tree()).find(node => node.props?.entry?.id === 'r-secret')
    assert.equal(secretEntry.props.entry.state, 'secret_open')
    pressRestart(view)
    await tick()
    assert.deepEqual(view.presses, ['r-restart'])
    assert.deepEqual(view.sent.length, 1, 'a press is not an answer')
    view.show({ requests: [secret] })
    assert.equal(entryNode(view, 'r-restart').props['data-state'], 'restart_requested')
    assert.match(text(entryNode(view, 'r-restart')), /Requested. Restarts once work finishes/)
    assert.equal(restartOption(view).props['aria-checked'], true, 'shown as chosen, in place')

    // The secret's own form sends its values to the secure endpoint only,
    // bound to the revision shown, and clears them before the request.
    const done = []
    const form = fakeForm('sk-live-value')
    const entry = renderHook(SecretEntry, { chatId: 'panel-chat', entry: secretEntry.props.entry, onDone: status => done.push(status) })
    try {
      const formNode = elements(entry.result.current).find(node => node.type === 'form')
      formNode.ref.current = form.form
      const sending = formNode.props.onSubmit({ preventDefault() {} })
      assert.equal(form.input.value, '', 'cleared before the network call')
      await sending
      await tick()
      const [name, args, body] = apiCalls.find(call => call[0] === 'submit')
      assert.equal(name, 'submit')
      assert.deepEqual(args.slice(0, 2), ['panel-chat', 'r-secret'])
      assert.deepEqual(body, { request_revision: 1, fields: { api_key: 'sk-live-value' } })
      assert.equal(args[2].fields.api_key, '', 'the sent copy is dropped too')
      assert.deepEqual(done, ['consuming'])
    } finally { entry.unmount() }
    assert.doesNotMatch(JSON.stringify(view.sent), /sk-live-value/, 'never through the answers endpoint')
  } finally { view.panel.unmount() }
})

for (const [outcome, says] of [
  ['offered', /didn’t confirm that press/],
  ['unavailable', /can’t restart right now/],
  ['gone', /changed before your press reached it/],
]) {
  test(`a failed Restart now press is never resent: the chat read once says ${outcome}`, async () => {
    const failure = Object.assign(new Error('lost'), { pressOutcome: outcome })
    const view = mount([restart], { press: () => { throw failure } })
    try {
      pressRestart(view)
      assert.match(text(entryNode(view, 'r-restart')), /Requesting the restart/)
      await tick()
      await tick()
      assert.deepEqual(view.presses, ['r-restart'], 'one press, no retry')
      assert.match(text(entryNode(view, 'r-restart')), says)
      assert.equal(submit(view.tree()).props.disabled, false, 'a deliberate press is still possible')
    } finally { view.panel.unmount() }
  })
}

test('a failed press the chat recorded reads as requested', async () => {
  const view = mount([restart], { press: () => { throw Object.assign(new Error('lost'), { pressOutcome: 'recorded' }) } })
  try {
    pressRestart(view)
    await tick()
    view.show({ requests: [] })
    assert.equal(entryNode(view, 'r-restart').props['data-state'], 'restart_requested')
    assert.deepEqual(view.presses, ['r-restart'])
  } finally { view.panel.unmount() }
})

test('drafts survive the panel going away and coming back', () => {
  let view = mount([tone])
  type(view, 'How formal?', 'Casual')
  view.panel.unmount()
  view = mount([tone])
  try {
    assert.equal(editor(view.tree(), 'How formal?').props.value, 'Casual')
  } finally { view.panel.unmount() }
})

test('an empty projection draws nothing', () => {
  const view = mount([])
  try { assert.equal(view.tree(), null) } finally { view.panel.unmount() }
})

// The upload routes as the panel's upload hook calls them; `release` lets a
// test hold an upload in flight.
function uploadServer() {
  const saved = globalThis.fetch
  let release = () => {}
  const held = new Promise(resolve => { release = resolve })
  globalThis.fetch = async (url, init) => {
    if (String(url).endsWith('/upload-limits')) return { ok: true, json: async () => ({ max_bytes: 1 << 20 }) }
    await held
    const file = init.body.get('files')
    return { ok: true, json: async () => [{ name: file.name, size: file.size, mime_type: file.type }] }
  }
  return { release, restore: () => { globalThis.fetch = saved } }
}
const filesOf = (view, id) => elements(entryNode(view, id))
  .find(node => node.props?.className === 'qcard__answer-files')?.props.children

test('a file attached to one answer travels with it, tagged by its request, and stays shown there while sent', async () => {
  const server = uploadServer()
  let release
  const ack = new Promise(resolve => { release = resolve })
  const view = mount([tone, publish, restart], { answer: () => ack })
  try {
    assert.equal(byClass(entryNode(view, 'r-restart'), 'qcard__attach').length, 0, 'a restart takes no files')
    editor(view.tree(), 'How formal?').props.onPasteFiles([new File(['abc'], 'brief.pdf', { type: 'application/pdf' })])
    await tick()
    assert.equal(submit(view.tree()).props.disabled, true, 'held while the file uploads')
    server.release()
    await tick(); await tick()
    assert.equal(entryNode(view, 'r-tone').props['data-state'], 'drafted', 'a file alone answers a question')
    assert.equal(submit(view.tree()).props.children, 'Submit 1 of 3 answers')
    click(submit(view.tree()))
    await tick(); await tick()
    assert.deepEqual(view.sent[0].answers, [{ request_id: 'r-tone', revision: 1 }])
    assert.deepEqual(view.sent[0].attachments, [{ name: 'brief.pdf', size: 3, mime_type: 'application/pdf', request_id: 'r-tone' }])
    // In place and read-only while it is sent: the chip became the sent
    // attachment, as the record that replaces it draws it.
    const shown = filesOf(view, 'r-tone')
    assert.deepEqual(shown.props.files.map(file => file.name), ['brief.pdf'])
    assert.equal(shown.props.readOnly, true, 'the same card it was attached as, without its remove, so nothing moves')
    const sentClip = byClass(entryNode(view, 'r-tone'), 'qcard__attach')[0]
    const inert = sentClip.props
    assert.equal(inert['aria-disabled'], 'true', 'the paperclip stays, inert')
    assert.equal(inert.htmlFor, undefined, 'a label for nothing: it opens no chooser')
    assert.equal(inert.tabIndex, undefined, 'and is not a stop for the keyboard, as a disabled button')
    assert.ok(!inert.className.includes('qcard__attach--spent'), 'beside a sent file it is still drawn')
    assert.deepEqual(filesOf(view, 'r-publish').props.files, [], 'no other answer holds it')
    view.show({ requests: [publish, restart] })
    release({ status: 'started' })
    await tick()
    assert.equal(entryNode(view, 'r-tone'), undefined, 'accepted, its record shows it')
    assert.deepEqual(filesOf(view, 'r-publish').props.files, [], 'and the file went with it')
  } finally { view.panel.unmount(); server.restore() }
})

test('attached files survive the panel going away and coming back', async () => {
  const server = uploadServer()
  server.release()
  let view = mount([tone])
  try {
    editor(view.tree(), 'How formal?').props.onPasteFiles([new File(['abc'], 'brief.pdf', { type: 'application/pdf' })])
    await tick(); await tick()
    view.panel.unmount()
    view = mount([tone])
    assert.deepEqual(filesOf(view, 'r-tone').props.files.map(file => file.name), ['brief.pdf'])
    assert.equal(entryNode(view, 'r-tone').props['data-state'], 'drafted')
  } finally { view.panel.unmount(); server.restore() }
})

test('an entry answered by a pick alone keeps its reply box, read-only, so nothing below moves', async () => {
  let release
  const ack = new Promise(resolve => { release = resolve })
  const view = mount([regions, restart], { answer: () => ack })
  try {
    click(option(view.tree(), 'US'))
    click(submit(view.tree()))
    const box = editor(view.tree(), 'Which regions?')
    assert.ok(box, 'the box stays')
    assert.equal(box.props.answered, true)
    view.show({ requests: [restart] })
    release({ status: 'started' })
    await tick()
    pressRestart(view)
    await tick()
    view.show({ requests: [] })
    assert.ok(editor(view.tree(), 'Restart Möbius now?'), 'a pressed restart keeps its box too')
  } finally { view.panel.unmount() }
})

test('a hidden request keeps its draft and files; one closed elsewhere moves what was typed to the message box', async () => {
  const server = uploadServer()
  server.release()
  const deleted = []
  const fetchUpload = globalThis.fetch
  globalThis.fetch = async (url, init) => {
    if (init?.method === 'DELETE') { deleted.push(String(url)); return { ok: true } }
    return fetchUpload(url, init)
  }
  const view = mount([tone, regions])
  try {
    type(view, 'How formal?', 'Casual')
    editor(view.tree(), 'How formal?').props.onPasteFiles(
      Array.from({ length: 20 }, (_, i) => new File(['abc'], `page-${i}.pdf`, { type: 'application/pdf' })))
    click(option(view.tree(), 'US'))
    await tick(); await tick()
    // Hidden while a barring card is pending, then shown again: all kept.
    view.show({ requests: [], hidden: true })
    view.show({ requests: [tone, regions], hidden: false })
    assert.equal(filesOf(view, 'r-tone').props.files.length, 20)
    assert.equal(editor(view.tree(), 'How formal?').props.value, 'Casual')
    assert.deepEqual(view.rescued, [])
    // The list is the server's versioned projection (the chat never applies
    // an older one): a list without it closes it, and the typed draft and
    // files move to the message box.
    view.show({ requests: [regions] })
    assert.deepEqual(view.rescued, [{ text: 'Casual', files: Array.from({ length: 20 }, (_, i) => `page-${i}.pdf`), focus: false }])
    assert.equal(entryNode(view, 'r-tone'), undefined)
    // Moved, not dropped: no upload is deleted, and new files fit.
    view.show({ requests: [tone, regions] })
    assert.equal(editor(view.tree(), 'How formal?').props.value, '', 'its draft moved out')
    assert.deepEqual(filesOf(view, 'r-tone').props.files, [])
    editor(view.tree(), 'How formal?').props.onPasteFiles([new File(['x'], 'map.pdf', { type: 'application/pdf' })])
    await tick(); await tick()
    assert.deepEqual(filesOf(view, 'r-tone').props.files.map(file => file.name), ['map.pdf'])
    assert.deepEqual(deleted, [], 'the server discards unsent uploads itself')
    // A pick alone survives a barring card hiding the list; closed, it is
    // dropped: only text or files are rescued.
    const count = view.rescued.length
    view.show({ requests: [], hidden: true })
    view.show({ requests: [tone, regions], hidden: false })
    assert.equal(option(view.tree(), 'US').props['aria-checked'], true)
    view.show({ requests: [tone] })
    view.show({ requests: [tone, regions] })
    assert.equal(option(view.tree(), 'US').props['aria-checked'], false)
    assert.equal(view.rescued.length, count, 'a pick is not typed text')
  } finally { view.panel.unmount(); server.restore() }
})

test('returning to a chat rescues closed restored text and completed files before clearing their drafts', () => {
  localStorage.setItem('qa-draft:panel-chat:owner-requests', JSON.stringify({ version: 1,
    drafts: {
      'r-tone': { revision: 1, text: 'Never lose this', selected: [] },
      'r-pick-only': { revision: 1, text: '', selected: ['0'] },
      'r-regions': { revision: 1, text: '', selected: ['1'] },
    },
    files: [{ name: 'brief.pdf', size: 5, mime_type: 'application/pdf', group: 'r-file-only', status: 'done' }],
  }))
  const view = mount([regions])
  try {
    assert.deepEqual(view.rescued, [], 'nothing moves on restored data alone')
    view.show({ authoritative: true }) // first server projection after reload/chat return
    assert.deepEqual(view.rescued, [{ text: 'Never lose this', files: ['brief.pdf'], focus: false }])
    assert.equal(option(view.tree(), 'US').props['aria-checked'], true, 'the still-open request keeps its pick')
    const saved = JSON.parse(localStorage.getItem('qa-draft:panel-chat:owner-requests'))
    assert.deepEqual(Object.keys(saved.drafts), ['r-regions'])
    assert.deepEqual(saved.files, [])
  } finally { view.panel.unmount() }
})

test('a permission refusal never invites another try', async () => {
  const forbidden = Object.assign(new Error('no'), { status: 403 })
  const view = mount([tone], { answer: () => { throw forbidden } })
  try {
    type(view, 'How formal?', 'Casual')
    click(submit(view.tree()))
    await tick()
    assert.match(text(view.tree()), /You can’t send these answers here/)
    assert.doesNotMatch(text(view.tree()), /Try again|again/)
  } finally { view.panel.unmount() }
})

test('an answer marked Updated is named by Submit instead of silently left out', () => {
  const view = mount([tone])
  try {
    type(view, 'How formal?', 'Casual')
    view.show({ requests: [{ ...tone, revision: 2, prompt: 'How formal, for customers?' }] })
    assert.match(text(entryNode(view, 'r-tone')), /Updated/)
    assert.equal(submit(view.tree()).props.children, 'Edit the updated answer to send it')
    assert.equal(submit(view.tree()).props.disabled, true)
  } finally { view.panel.unmount() }
})

test('a Restart now picked beside answers is pressed only once those answers are accepted', async () => {
  const refused = Object.assign(new Error('changed'), { status: 409, code: 'request_changed', detail: { code: 'request_changed', request_ids: ['r-tone'] } })
  let refuse = true
  const view = mount([tone, restart], { answer: () => { if (refuse) throw refused; return { status: 'started' } } })
  try {
    type(view, 'How formal?', 'Casual')
    click(restartOption(view))
    click(submit(view.tree()))
    await tick(); await tick()
    assert.deepEqual(view.presses, [], 'refused answers press nothing')
    refuse = false
    type(view, 'How formal?', 'Casual again')
    click(submit(view.tree()))
    await tick(); await tick()
    assert.deepEqual(view.presses, ['r-restart'])
  } finally { view.panel.unmount() }
})

test('a tap on the paperclip opens the chooser for that entry, and the chosen file is sent with its answer', async () => {
  const server = uploadServer()
  server.release()
  const view = mount([tone, publish])
  try {
    const clip = () => byClass(entryNode(view, 'r-publish'), 'qcard__attach')[0]
    // The tap opens the chat's chooser for this entry, through the label's
    // own activation; the chosen file is attached to it and sent with its
    // answer.
    let prevented = false
    clip().props.onClick({ detail: 1, currentTarget: {}, preventDefault() { prevented = true } })
    assert.equal(prevented, false, 'the label opens the chooser natively')
    assert.deepEqual(view.picks, [{ requestId: 'r-publish', revision: 1 }], 'the chooser opens for this entry')
    assert.equal(view.attachRef.current(view.picks[0], [new File(['png'], 'shot.png', { type: 'image/png' })]), true)
    await tick(); await tick()
    assert.deepEqual(filesOf(view, 'r-publish').props.files.map(file => file.name), ['shot.png'])
    assert.deepEqual(filesOf(view, 'r-tone').props.files, [])
    click(submit(view.tree()))
    await tick(); await tick()
    assert.deepEqual(view.sent[0].attachments, [{ name: 'shot.png', size: 3, mime_type: 'image/png', request_id: 'r-publish' }])
  } finally {
    view.panel.unmount(); server.restore()
  }
})

// New rows can be inserted above the block (a turn that ends moves it to the
// new end). Keyed as a row of entries, the scroll controller holds the
// reader's place on an entry (the one worked in first) rather than on a row
// above the block, which pushed the entry being typed in off the screen.
test('the panel is a keyed row of entries the scroll controller can hold by key', () => {
  const view = mount([tone, regions])
  try {
    const row = elements(view.tree()).find(node => node.type === 'li')
    assert.equal(row.props['data-key'], 'owner-requests')
    assert.ok('data-anchor-entries' in row.props)
    assert.deepEqual(
      elements(view.tree()).filter(node => node.props?.['data-request-id']).map(node => node.props['data-scroll-anchor-key']),
      ['request:r-tone', 'request:r-regions'],
    )
  } finally { view.panel.unmount() }
})

// What a record keeps of an entry: the same element tree the block drew once
// the answer was sent, so the entry keeps its height when the block leaves.
// The block's scroll hold key is its own, not layout.
const entryTree = node => text(node).replace(/"data-scroll-anchor-key":"[^"]*",/, '')
const asked = request => Object.fromEntries(Object.entries(request).filter(([name]) => ['id', 'kind', 'prompt', 'context', 'options', 'multiple'].includes(name)))

// The record replaces the entries being sent, in the commit that accepts
// them, at the same size: only the paint changes (they grey, an unused
// paperclip is no longer drawn), never a box.
const paintless = node => entryTree(node)
  .replace(/"data-state":"(sending|sent)"/g, '"data-state":"sent"')
  .replace(/ qcard__attach--spent/g, '').replace(/,"aria-hidden":true/g, '')
  .replace(/"aria-disabled":"true",?/g, '').replace(/"(onClick|onPointerDown|onKeyDown|htmlFor|role|tabIndex)":[^,}]*,?/g, '')

test('an answered entry looks the same being sent in the block and in the record that replaces it', async () => {
  const view = mount([tone, regions, publish], { answer: () => new Promise(() => {}) })
  try {
    type(view, 'How formal?', 'Casual')
    click(option(view.tree(), 'US'))
    type(view, 'Which regions?', 'and APAC')
    click(submit(view.tree()))
    const record = renderHook(AnsweredBlock, { chatId: 'panel-chat', answers: [
      { key: 'tone', kind: 'question', prompt: 'How formal?', text: 'Casual', asked: asked(tone) },
      { key: 'regions', kind: 'question', prompt: 'Which regions?', selected: ['US'], chosen: ['1'], text: 'and APAC', asked: asked(regions) },
    ] })
    try {
      const inRecord = id => elements(record.result.current).find(node => node.props?.['data-request-id'] === id)
      for (const id of ['r-tone', 'r-regions']) {
        assert.equal(entryNode(view, id).props['data-state'], 'sending')
        assert.equal(paintless(inRecord(id)), paintless(entryNode(view, id)), `${id} keeps its layout`)
      }
      // The unanswered question is traced once at its original asking reply,
      // not repeated inside this answer record.
      assert.equal(inRecord('r-publish'), undefined)
      assert.doesNotMatch(text(record.result.current), /Publish the notes\?|You answered/)
    } finally { record.unmount() }
  } finally { view.panel.unmount() }
})

// "I answer, it grays out but stays the same as is": a block answered in full
// and the record that replaces it when the server accepts it are the same
// block, its foot included, so nothing changes size where it was asked.
test('a block answered in full and the record that replaces it are the same, foot included', async () => {
  const view = mount([tone, regions], { answer: () => new Promise(() => {}) })
  try {
    type(view, 'How formal?', 'Casual')
    click(option(view.tree(), 'US'))
    click(submit(view.tree()))
    const record = renderHook(AnsweredBlock, { chatId: 'panel-chat', answers: [
      { key: 'tone', kind: 'question', prompt: 'How formal?', text: 'Casual', asked: asked(tone) },
      { key: 'regions', kind: 'question', prompt: 'Which regions?', selected: ['US'], chosen: ['1'], asked: asked(regions) },
    ] })
    try {
      const section = tree => elements(tree).find(node => String(node.props?.className || '').split(' ').includes('owner-requests'))
      // Drawn boxes only: the block's hidden file input takes no room.
      const shape = node => elements(node.props.children).filter(child => typeof child?.type === 'string' && child.props.type !== 'file')
        .map(child => `${child.type}.${String(child.props.className || '').split(' ')[0]}`)
      assert.deepEqual(shape(section(record.result.current)), shape(section(view.tree())))
      const foot = tree => byClass(tree, 'owner-requests__foot')[0]
      assert.equal(byClass(foot(view.tree()), 'qcard__submit').length, 1)
      assert.equal(byClass(foot(record.result.current), 'qcard__submit').length, 1, 'one button box in each foot')
      assert.equal(submit(view.tree()).props.children, 'Submitting…')
      assert.equal(submit(record.result.current).props.children, 'Submitted')
      assert.equal(submit(record.result.current).props.disabled, true)
      // Sent with no file, the record's paperclip keeps its place but is not
      // drawn, focused or announced.
      const clips = byClass(record.result.current, 'qcard__attach')
      assert.equal(clips.length, 2, 'each row keeps its paperclip box')
      for (const clip of clips) {
        assert.ok(clip.props.className.split(' ').includes('qcard__attach--spent'))
        assert.equal(clip.props.tabIndex, undefined, 'not a keyboard stop')
        assert.equal(clip.props['aria-hidden'], true)
      }
      assert.equal(byClass(view.tree(), 'qcard__attach').length, 2)
    } finally { record.unmount() }
  } finally { view.panel.unmount() }
})

test('an answer sent from here is never rescued, nor held once accepted', async () => {
  const view = mount([tone, regions])
  try {
    type(view, 'How formal?', 'Casual')
    click(submit(view.tree()))
    await tick()
    view.show({ requests: [regions] })
    assert.equal(entryNode(view, 'r-tone'), undefined)
    assert.deepEqual(view.rescued, [], 'an answer sent from here is never rescued')
  } finally { view.panel.unmount() }
})

test('a partial Submit keeps the unanswered entries until it is accepted; stepped aside they fold, leaving no slot', async () => {
  let release
  const ack = new Promise(resolve => { release = resolve })
  const view = mount([tone, regions, publish], { answer: () => ack })
  try {
    type(view, 'How formal?', 'Casual')
    click(option(view.tree(), 'Not now'))
    click(submit(view.tree()))
    // On its way, the answers are drawn in place, the rest as they were.
    assert.deepEqual(byClass(view.tree(), 'qcard__q').map(node => [node.props['data-request-id'], node.props['data-state']]),
      [['r-tone', 'sending'], ['r-regions', 'offered'], ['r-publish', 'sending']])
    // Accepted: the chat commits the record, the new list and the turn it
    // started (the block steps aside) in one commit.
    view.show({ requests: [regions], presentation: ASIDE })
    release({ status: 'started' })
    await tick()
    assert.equal(view.tree(), null, 'nothing is drawn: the record stands for the answers, the trace for the rest')
    assert.equal(view.draws.at(-1), false)
    // The turn ends: the still-open entry is drawn again.
    view.show({ presentation: LIVE })
    assert.deepEqual(byClass(view.tree(), 'qcard__q').map(node => node.props['data-request-id']), ['r-regions'])
  } finally { view.panel.unmount() }
})

test('a delayed acknowledgement after a closed projection never draws the answer beside its record', async () => {
  let release
  const ack = new Promise(resolve => { release = resolve })
  const view = mount([tone, regions], { answer: () => ack })
  try {
    type(view, 'How formal?', 'Casual')
    click(submit(view.tree()))
    assert.equal(entryNode(view, 'r-tone').props['data-state'], 'sending')
    // The list dropped it before the response: its record is drawn already.
    view.show({ requests: [regions] })
    assert.equal(entryNode(view, 'r-tone'), undefined)
    release({ status: 'started' })
    await tick()
    assert.equal(entryNode(view, 'r-tone'), undefined)
  } finally { view.panel.unmount() }
})

test('a press held on the block keeps the owner in it until it is released', () => {
  const listeners = new Map()
  globalThis.window = { addEventListener: (type, fn) => listeners.set(type, fn), removeEventListener: type => listeners.delete(type) }
  const engaged = []
  const view = mount([tone])
  try {
    view.show({ onEngagedChange: value => engaged.push(value) })
    const row = elements(view.tree()).find(node => node.props?.['data-key'] === 'owner-requests')
    row.props.onPointerDown({})
    assert.deepEqual(engaged, [true])
    listeners.get('pointerup')()
    assert.deepEqual(engaged, [true, false])
    assert.equal(listeners.size, 0)
  } finally { view.panel.unmount(); delete globalThis.window }
})

test('focus follows rescued text to the message box only from the entry the owner was in', () => {
  const view = mount([tone, regions])
  try {
    type(view, 'How formal?', 'Casual')
    type(view, 'Which regions?', 'Europe first')
    const row = () => elements(view.tree()).find(node => node.props?.['data-key'] === 'owner-requests')
    row().props.onFocus({ target: { closest: () => ({ dataset: { requestId: 'r-regions' } }) } })
    // Withdrawn by the agent: not the entry the owner was in.
    view.show({ requests: [regions] })
    assert.deepEqual(view.rescued, [{ text: 'Casual', files: [], focus: false }])
    // Resolved under the owner's caret.
    view.show({ requests: [] })
    assert.deepEqual(view.rescued.at(-1), { text: 'Europe first', files: [], focus: true })
  } finally { view.panel.unmount() }
})

test('an answer whose response was lost is not moved to the message box when its request closes', async () => {
  const view = mount([tone, regions], { answer: () => { throw new Error('network') } })
  try {
    type(view, 'How formal?', 'Casual')
    click(submit(view.tree()))
    await tick()
    // It most likely landed: the request closes, nothing is moved.
    view.show({ requests: [regions] })
    assert.deepEqual(view.rescued, [])
  } finally { view.panel.unmount() }
})

// The workspace keeps a copy of a chat mounted in each world; both render
// the chat's one record (ownerRequestsStore.js), and only the copy on screen
// rescues into the chat's message box. The harness runs one panel at a time,
// so the other world's copy acts here on the shared record directly.
const SAVED = 'qa-draft:panel-chat:owner-requests'
const savedDrafts = () => JSON.parse(localStorage.getItem(SAVED) || '{"drafts":{}}').drafts
const otherCopy = action => dispatchOwnerRequests(ownerRequestsRecord('panel-chat'), action)
const changed = Object.assign(new Error('changed'), { status: 409, code: 'request_changed', detail: { code: 'request_changed', request_ids: ['r-tone'] } })

test('an offscreen copy never rescues an answer the copy on screen sent, and shows it sent', () => {
  const view = mount([tone, regions])
  view.show({ offscreen: true, authoritative: true })
  try {
    type(view, 'How formal?', 'Casual')
    // The other copy, on screen, submits it.
    const entry = view => ({ id: 'r-tone', index: 0, request: tone, answer: ownerRequestsRecord('panel-chat').state.drafts['r-tone'], files: [] })
    otherCopy({ type: 'submit', entries: [entry()], cid: 'cid-other' })
    view.show({ requests: [regions] })
    assert.deepEqual(view.rescued, [], 'an offscreen copy moves nothing to the message box')
    view.show({ offscreen: false })
    assert.deepEqual(view.rescued, [], 'nor on coming on screen: the answer is on its way')
    otherCopy({ type: 'submit_ok' })
    view.show({ requests: [regions] })
    assert.deepEqual(view.rescued, [])
    assert.equal(savedDrafts()['r-tone'], undefined, 'accepted: its draft goes')
  } finally { view.panel.unmount(); localStorage.removeItem(SAVED) }
})

// An app's answer sheet (OwnerRequestAnswerSheet) is this panel over the same
// record, listing one of the chat's requests while the chat's own block, here
// the other copy, may hold them all.
test('an app’s sheet for one request sends only its answer and leaves the block’s other drafts', async () => {
  const sheet = mount([publish])
  sheet.show({ onlyListed: true })
  try {
    otherCopy({ type: 'type', request: tone, text: 'Casual' })
    otherCopy({ type: 'type', request: publish, text: 'why now?' })
    assert.equal(editor(sheet.tree(), 'Publish the notes?').props.value, 'why now?', 'the block’s reply, to go on with')
    type(sheet, 'Publish the notes?', 'why now? and who reviewed it?')
    click(submit(sheet.tree()))
    await tick()
    assert.deepEqual(sheet.sent[0].answers, [{ request_id: 'r-publish', revision: 1, text: 'why now? and who reviewed it?' }])
    assert.deepEqual(sheet.rescued, [])
    sheet.panel.unmount()
    assert.deepEqual(Object.keys(savedDrafts()), ['r-tone'])
    assert.equal(savedDrafts()['r-tone'].text, 'Casual')
  } finally { sheet.panel.unmount(); localStorage.removeItem(SAVED) }
})

// A Submit whose response never came: whether it was saved is not known.
const lost = () => { throw new Error('network') }

test('after a lost response in an app’s sheet, the block’s next answer goes out as its own submission', async () => {
  const sheet = mount([publish], { answer: lost })
  let block
  try {
    otherCopy({ type: 'type', request: tone, text: 'Casual' })
    sheet.show({ onlyListed: true })
    click(option(sheet.tree(), 'Publish'))
    click(submit(sheet.tree()))
    await tick()
    // The chat's block, before it has heard whether that approval was saved.
    // Under the sheet's cid the server would take the reply for a repeat of
    // the approval, answer that all is well, and never look at it.
    block = mount([tone], { fresh: false })
    sheet.panel.unmount()
    click(submit(block.tree()))
    await tick()
    assert.deepEqual(block.sent[0].answers, [{ request_id: 'r-tone', revision: 1, text: 'Casual' }])
    assert.notEqual(block.sent[0].cid, sheet.sent[0].cid)
  } finally { block?.panel.unmount(); sheet.panel.unmount(); localStorage.removeItem(SAVED) }
})

test('a reply an app’s sheet could not save is moved to the message box when its request closes later', async () => {
  const notSaved = () => { throw Object.assign(new Error('restarting'), { status: 503, answersRecorded: false, answersNotRecorded: true }) }
  const sheet = mount([tone], { answer: notSaved })
  let block
  try {
    sheet.show({ onlyListed: true })
    type(sheet, 'How formal?', 'Casual')
    click(submit(sheet.tree()))
    await tick()
    sheet.panel.unmount()
    // The agent withdraws the question before the chat is opened again.
    block = mount([regions], { fresh: false })
    block.show({ authoritative: true })
    assert.deepEqual(block.rescued.map(({ text }) => text), ['Casual'])
  } finally { block?.panel.unmount(); sheet.panel.unmount(); localStorage.removeItem(SAVED) }
})

test('sent again after a lost response, the same answers or fewer of them keep their submission’s cid', async () => {
  const panels = []
  const shown = (requests, options) => { const view = mount(requests, { answer: lost, ...options }); panels.push(view.panel); return view }
  try {
    const block = shown([tone, publish])
    type(block, 'How formal?', 'Casual')
    click(option(block.tree(), 'Publish'))
    click(submit(block.tree()))
    await tick()
    click(submit(block.tree()))
    await tick()
    const { cid } = block.sent[0]
    assert.equal(block.sent[1].cid, cid, 'a repeat, which the server answers without a second write')
    // One of the two again, from an app's sheet over the same record.
    const sheet = shown([tone], { fresh: false })
    sheet.show({ onlyListed: true })
    click(submit(sheet.tree()))
    await tick()
    assert.deepEqual(sheet.sent[0].answers, [{ request_id: 'r-tone', revision: 1, text: 'Casual' }])
    assert.equal(sheet.sent[0].cid, cid)
    // That one may be all the server saved, so both together are new again.
    const again = shown([tone, publish], { fresh: false })
    click(submit(again.tree()))
    await tick()
    assert.equal(again.sent[0].answers.length, 2)
    assert.notEqual(again.sent[0].cid, cid)
  } finally { for (const panel of panels) panel.unmount(); localStorage.removeItem(SAVED) }
})

test('an app’s sheet never draws what the block pressed or sent for another request', () => {
  const sheet = mount([publish])
  try {
    otherCopy({ type: 'press', entry: { id: 'r-restart', index: 0, request: restart, answer: null, files: [] } })
    assert.ok(entryNode(sheet, 'r-restart'), 'the chat’s block shows it')
    sheet.show({ onlyListed: true })
    assert.equal(entryNode(sheet, 'r-restart'), undefined)
    assert.ok(entryNode(sheet, 'r-publish'))
  } finally { sheet.panel.unmount(); localStorage.removeItem(SAVED) }
})

test('typing left on a request closed while off screen is rescued once, on coming on screen', () => {
  const view = mount([tone, regions])
  view.show({ authoritative: true })
  type(view, 'How formal?', 'Casual')
  view.show({ offscreen: true })
  try {
    view.show({ requests: [regions] })
    assert.deepEqual(view.rescued, [])
    assert.equal(savedDrafts()['r-tone'].text, 'Casual', 'kept for the copy that comes on screen')
    view.show({ offscreen: false })
    assert.deepEqual(view.rescued, [{ text: 'Casual', files: [], focus: false }])
    assert.equal(savedDrafts()['r-tone'], undefined)
    view.show({ offscreen: true })
    view.show({ offscreen: false })
    assert.equal(view.rescued.length, 1, 'once')
  } finally { view.panel.unmount(); localStorage.removeItem(SAVED) }
})

test('coming on screen under a barring card, typing on a request closed meanwhile is rescued once when it lifts', () => {
  const view = mount([tone, regions])
  view.show({ authoritative: true })
  type(view, 'How formal?', 'Casual')
  view.show({ offscreen: true })
  try {
    view.show({ offscreen: false, requests: [], hidden: true })
    assert.deepEqual(view.rescued, [], 'a barring card closes nothing')
    view.show({ requests: [regions], hidden: false })
    assert.deepEqual(view.rescued, [{ text: 'Casual', files: [], focus: false }])
  } finally { view.panel.unmount(); localStorage.removeItem(SAVED) }
})

test('coming on screen, a copy waits for a list read after it is shown before judging what closed', () => {
  const view = mount([tone, regions])
  view.show({ authoritative: true })
  type(view, 'How formal?', 'Casual')
  // Off screen the chat view's list goes stale, so it is no longer current.
  view.show({ offscreen: true, authoritative: false })
  try {
    // The stale list still lists a request the other copy saw close; one
    // listing tone is never taken as closing anything either.
    view.show({ offscreen: false, requests: [regions] })
    assert.deepEqual(view.rescued, [], 'nothing judged on a stale list')
    view.show({ requests: [regions], authoritative: true })
    assert.deepEqual(view.rescued, [{ text: 'Casual', files: [], focus: false }])
  } finally { view.panel.unmount(); localStorage.removeItem(SAVED) }
})

test('typing in the other copy shows here at once', () => {
  const view = mount([tone])
  view.show({ offscreen: true })
  try {
    otherCopy({ type: 'type', request: tone, text: 'Formal' })
    assert.equal(editor(view.tree(), 'How formal?').props.value, 'Formal')
    assert.equal(savedDrafts()['r-tone'].text, 'Formal', 'and is saved')
  } finally { view.panel.unmount(); localStorage.removeItem(SAVED) }
})

test('an answer refused while its copy is off screen is typing again here, rescued when its request closes', async () => {
  let refuse
  const view = mount([tone, regions], { answer: () => new Promise((_, reject) => { refuse = reject }) })
  view.show({ authoritative: true })
  try {
    type(view, 'How formal?', 'Casual')
    click(submit(view.tree()))
    await tick()
    // This copy leaves the screen with the answer on its way; the refusal
    // lands in the chat's record, which the copy on screen renders.
    view.show({ offscreen: true })
    refuse(changed)
    await tick(); await tick()
    assert.equal(savedDrafts()['r-tone'].sent, undefined, 'saved as typing again')
    assert.equal(ownerRequestsRecord('panel-chat').state.drafts['r-tone'].sent, undefined)
    view.show({ offscreen: false })
    view.show({ requests: [regions] })
    assert.deepEqual(view.rescued, [{ text: 'Casual', files: [], focus: false }])
  } finally { view.panel.unmount(); localStorage.removeItem(SAVED) }
})

test('a refusal landing never puts its reply over an edit made meanwhile in the other copy', async () => {
  let refuse
  const view = mount([tone], { answer: () => new Promise((_, reject) => { refuse = reject }) })
  view.show({ authoritative: true })
  try {
    type(view, 'How formal?', 'Casual')
    click(submit(view.tree()))
    await tick()
    view.show({ offscreen: true })
    refuse(changed)
    await tick(); await tick()
    otherCopy({ type: 'type', request: tone, text: 'Casual, but warm' })
    assert.equal(savedDrafts()['r-tone'].text, 'Casual, but warm')
    view.show({ offscreen: false })
    assert.equal(editor(view.tree(), 'How formal?').props.value, 'Casual, but warm')
  } finally { view.panel.unmount(); localStorage.removeItem(SAVED) }
})

test('a file that finishes uploading while its copy is off screen is attached for both copies and saved', async () => {
  const server = uploadServer()
  const view = mount([tone])
  try {
    editor(view.tree(), 'How formal?').props.onPasteFiles([new File(['abc'], 'brief.pdf', { type: 'application/pdf' })])
    await tick()
    view.show({ offscreen: true })
    server.release()
    await tick(); await tick()
    assert.deepEqual(ownerRequestsRecord('panel-chat').state.files.map(file => file.name), ['brief.pdf'])
    view.show({ offscreen: false })
    assert.deepEqual(filesOf(view, 'r-tone').props.files.map(file => file.name), ['brief.pdf'])
  } finally { view.panel.unmount(); server.restore(); localStorage.removeItem(SAVED) }
})

test('a file still uploading for a closed request is handed to the message box once, by the copy on screen', async () => {
  const server = uploadServer()
  const view = mount([tone, regions])
  view.show({ authoritative: true })
  try {
    type(view, 'How formal?', 'Casual')
    editor(view.tree(), 'How formal?').props.onPasteFiles([new File(['abc'], 'brief.pdf', { type: 'application/pdf' })])
    await tick()
    view.show({ requests: [regions] })
    assert.deepEqual(view.rescued, [{ text: 'Casual', files: [], focus: false }], 'the text moves at once')
    // The file lands while this copy is off screen: the other copy hands it
    // over; this one must not as well, now or on coming back.
    view.show({ offscreen: true })
    server.release()
    await tick(); await tick()
    assert.equal(view.rescued.length, 1, 'an offscreen copy hands nothing over')
    view.show({ offscreen: false })
    assert.deepEqual(view.rescued.slice(1), [{ text: '', files: ['brief.pdf'], focus: false }], 'handed over once, on screen')
    view.show({ offscreen: true })
    view.show({ offscreen: false })
    assert.equal(view.rescued.length, 2, 'once')
    assert.deepEqual(ownerRequestsRecord('panel-chat').state.files, [])
  } finally { view.panel.unmount(); server.restore(); localStorage.removeItem(SAVED) }
})

test('coming on screen while a closed request’s file uploads never moves its text a second time', async () => {
  const server = uploadServer()
  const view = mount([tone, regions])
  view.show({ authoritative: true })
  try {
    type(view, 'How formal?', 'Casual')
    editor(view.tree(), 'How formal?').props.onPasteFiles([new File(['abc'], 'brief.pdf', { type: 'application/pdf' })])
    await tick()
    view.show({ requests: [regions] })
    view.show({ offscreen: true })
    view.show({ offscreen: false })
    assert.deepEqual(view.rescued, [{ text: 'Casual', files: [], focus: false }])
    server.release()
    await tick(); await tick()
    assert.deepEqual(view.rescued.slice(1), [{ text: '', files: ['brief.pdf'], focus: false }])
  } finally { view.panel.unmount(); server.restore(); localStorage.removeItem(SAVED) }
})

test('a file sent while the block is gone and drawn again does not come back once the answer is accepted', async () => {
  const server = uploadServer()
  server.release()
  let accept
  const view = mount([tone], { answer: () => new Promise(resolve => { accept = resolve }) })
  view.show({ authoritative: true })
  try {
    editor(view.tree(), 'How formal?').props.onPasteFiles([new File(['abc'], 'brief.pdf', { type: 'application/pdf' })])
    await tick(); await tick()
    click(submit(view.tree()))
    await tick()
    // The block leaves the page and is drawn again while the answer is on
    // its way: the record and its upload list are the same ones.
    view.panel.unmount()
    const again = mount([tone], { fresh: false })
    again.show({ authoritative: true })
    accept({ status: 'started' })
    await tick(); await tick()
    again.show({ requests: [] })
    again.show({ requests: [{ ...tone, revision: 2 }] })
    assert.deepEqual(filesOf(again, 'r-tone').props.files, [], 'the sent file is gone for good')
    assert.deepEqual(ownerRequestsRecord('panel-chat').state.files, [])
    assert.deepEqual(again.rescued, [])
    again.panel.unmount()
  } finally { server.restore(); localStorage.removeItem(SAVED) }
})

test('an agent’s "(Recommended)" shows as a tag beside the label; the answer sent keeps the option as asked', async () => {
  const pick = {
    id: 'r-pick', key: 'pick', kind: 'question', revision: 1, prompt: 'Which path?',
    options: [{ id: '0', label: 'Copy first (Recommended)' }, { id: '1', label: 'Rewrite lazily ( recommended ) ' }, { id: '2', label: 'Recommended reading' }],
  }
  const view = mount([pick])
  try {
    const first = option(view.tree(), 'Copy first')
    assert.ok(first, 'the label is shown without the suffix')
    assert.equal(byClass(first, 'qcard__opt-tag')[0]?.props.children, 'Recommended')
    assert.ok(option(view.tree(), 'Rewrite lazily'), 'any case, inner and trailing spaces')
    const plain = option(view.tree(), 'Recommended reading')
    assert.equal(byClass(plain, 'qcard__opt-tag').length, 0, 'only a trailing "(Recommended)" is a tag')
    assert.doesNotMatch(text(view.tree()), /\(Recommended\)/i)
    click(first)
    click(submit(view.tree()))
    await tick()
    assert.deepEqual(view.sent[0].answers, [{ request_id: 'r-pick', revision: 1, selected: ['0'] }])
    // The record matches the stored label to the option and shows it the same way.
    const record = renderHook(AnsweredBlock, {
      chatId: 'panel-chat',
      answers: [{ key: 'pick', kind: 'question', prompt: 'Which path?', selected: ['Copy first (Recommended)'], asked: { id: 'r-pick', kind: 'question', prompt: 'Which path?', options: pick.options } }],
    })
    try {
      const chosen = option(record.result.current, 'Copy first')
      assert.equal(chosen.props['aria-checked'], true)
      assert.equal(byClass(chosen, 'qcard__opt-tag')[0]?.props.children, 'Recommended')
    } finally { record.unmount() }
  } finally { view.panel.unmount() }
})

test('an app’s suggestion only tags its option on its request; nothing is picked or sent until the owner taps', async () => {
  const pick = {
    id: 'r-pick', key: 'pick', kind: 'question', revision: 1, prompt: 'Which path?',
    options: [{ id: '0', label: 'Copy first (Recommended)' }, { id: '1', label: 'Rewrite lazily' }],
  }
  const view = mount([pick, publish])
  try {
    view.show({ suggestion: { requestId: 'r-pick', label: 'Copy first (Recommended)', by: 'Planner' } })
    const tagOf = label => byClass(option(view.tree(), label), 'qcard__opt-tag')[0]?.props.children
    assert.equal(tagOf('Copy first'), 'Recommended · Suggested by Planner')
    assert.equal(tagOf('Rewrite lazily'), undefined)
    view.show({ suggestion: { requestId: 'r-pick', label: 'Rewrite lazily', by: 'Planner' } })
    assert.equal(tagOf('Rewrite lazily'), 'Suggested by Planner')
    // Another request's option with the same label is not tagged.
    view.show({ suggestion: { requestId: 'r-pick', label: 'Publish', by: 'Planner' } })
    assert.equal(tagOf('Publish'), undefined)
    assert.equal(option(view.tree(), 'Rewrite lazily').props['aria-checked'], false)
    assert.equal(submit(view.tree()).props.disabled, true)
    click(option(view.tree(), 'Rewrite lazily'))
    click(submit(view.tree()))
    await tick()
    assert.deepEqual(view.sent[0].answers, [{ request_id: 'r-pick', revision: 1, selected: ['1'] }])
  } finally { view.panel.unmount() }
})

test('a surface’s submit gate decides Submit and a reply box’s Enter alike', async () => {
  const view = mount([tone])
  try {
    let counts = false
    const asked = []
    const enter = { key: 'Enter' }
    view.show({ submitGate: event => { asked.push(event === enter ? 'enter' : 'click'); return counts } })
    type(view, 'How formal?', 'Casual')
    // Refused either way: nothing is sent, and the reply stays to send.
    editor(view.tree(), 'How formal?').props.onSubmitShortcut(null, enter)
    click(submit(view.tree()))
    await tick()
    assert.deepEqual([view.sent, asked], [[], ['enter', 'click']])
    assert.equal(editor(view.tree(), 'How formal?').props.value, 'Casual')
    counts = true
    editor(view.tree(), 'How formal?').props.onSubmitShortcut(null, enter)
    await tick()
    assert.deepEqual(view.sent.map(body => body.answers), [[{ request_id: 'r-tone', revision: 1, text: 'Casual' }]])
  } finally { view.panel.unmount() }
})

test('a reply box’s Enter hands its key event to the submit shortcut, for the gate to judge', () => {
  const shortcuts = []
  const box = renderHook(CustomAnswerArea, {
    canSubmit: true, value: 'Casual', onChange: () => {},
    onSubmitShortcut: (card, event) => shortcuts.push([card, event]),
  })
  try {
    const textarea = elements(box.result.current).find(node => node.type === 'textarea')
    const card = { id: 'card' }
    const enter = { key: 'Enter', preventDefault() {}, currentTarget: { closest: () => card } }
    textarea.props.onKeyDown(enter)
    assert.deepEqual(shortcuts, [[card, enter]])
  } finally { box.unmount() }
})

test('the owner’s own reply is the last row of an entry, numbered after the options', () => {
  const view = mount([regions, publish, tone])
  try {
    for (const id of ['r-regions', 'r-publish']) {
      const node = entryNode(view, id)
      const children = elements(node.props.children).filter(child => child.props?.className && /qcard__(opts|answer-row)/.test(child.props.className))
      assert.deepEqual(children.map(child => child.props.className.split(' ')[0]), ['qcard__opts', 'qcard__answer-row'], `${id}: options, then the reply row`)
      const options = byClass(children[0], 'owner-requests__opt').length
      const marks = byClass(node, 'qcard__mark--num').map(mark => mark.props.children)
      assert.deepEqual(marks, [...Array.from({ length: options }, (_, i) => i + 1), options + 1], `${id}: the reply row takes the next number`)
    }
    assert.equal(editor(view.tree(), 'Which regions?').props.placeholder, 'Something else…')
    // A free-text question's reply row stands alone, unnumbered.
    assert.equal(byClass(entryNode(view, 'r-tone'), 'qcard__mark--num').length, 0)
    assert.equal(editor(view.tree(), 'How formal?').props.placeholder, 'Type your answer…')
    // The paperclip sits at the end of the reply row.
    const row = byClass(entryNode(view, 'r-regions'), 'qcard__answer-row')[0]
    const parts = elements(row.props.children).filter(child => child !== row && /qcard__(composer|attach)/.test(child.props?.className || ''))
    assert.deepEqual(parts.map(child => child.props.className.split(' ')[0]), ['qcard__composer', 'qcard__attach'])
  } finally { view.panel.unmount() }
})

// "it's not clear ... what is multiple choice and what is multi selection":
// round number chips for one choice (radio), square ones for several
// (checkbox) that show a tick once chosen, and a quiet "Select all that
// apply" under a multiple-selection question only, in the record too.
test('one choice reads as round chips, several as square ones with a tick and a hint', async () => {
  const view = mount([regions, publish, restart, tone])
  const shapes = node => byClass(node, 'qcard__mark--num').map(mark => mark.props.className.split(' ').filter(name => /^qcard__mark--num-/.test(name)).join())
  const hints = node => byClass(node, 'owner-requests__hint').map(hint => hint.props.children)
  try {
    assert.deepEqual(shapes(entryNode(view, 'r-regions')), ['qcard__mark--num-box', 'qcard__mark--num-box', 'qcard__mark--num-box'],
      'several: square, the own reply row too')
    assert.deepEqual(shapes(entryNode(view, 'r-publish')), ['qcard__mark--num-round', 'qcard__mark--num-round', 'qcard__mark--num-round'],
      'an approval is one choice: round')
    assert.deepEqual(shapes(entryNode(view, 'r-restart')), ['qcard__mark--num-round', 'qcard__mark--num-round'], 'a restart is one choice: round')
    assert.deepEqual(hints(entryNode(view, 'r-regions')), ['Select all that apply'])
    for (const id of ['r-publish', 'r-restart', 'r-tone']) assert.deepEqual(hints(entryNode(view, id)), [], `${id}: no hint`)
    // The hint is plain text in reading order, named by nothing, so it is read once.
    assert.doesNotMatch(text(entryNode(view, 'r-regions')), /aria-describedby":"[^"]*hint/)
    // The roles stay: a radio group and a group of checkboxes.
    assert.equal(byClass(entryNode(view, 'r-regions'), 'qcard__opts')[0].props.role, 'group')
    assert.equal(option(view.tree(), 'EU').props.role, 'checkbox')
    assert.equal(option(view.tree(), 'Publish').props.role, 'radio')

    const marks = id => byClass(entryNode(view, id), 'qcard__mark--num')
    const ticked = mark => elements(mark.props.children).some(child => child?.props?.className === 'qcard__mark-tick')
    click(option(view.tree(), 'US'))
    click(option(view.tree(), 'Publish'))
    assert.deepEqual(marks('r-regions').map(ticked), [false, true, false], 'a chosen square chip shows a tick in place of its number')
    assert.deepEqual(marks('r-regions').map(mark => (ticked(mark) ? 'tick' : mark.props.children)), [1, 'tick', 3])
    assert.deepEqual(marks('r-publish').map(mark => mark.props.children), [1, 2, 3], 'a chosen round chip keeps its number')
    type(view, 'Which regions?', 'and APAC')
    assert.equal(ticked(marks('r-regions')[2]), true, 'the own reply row, once typed in, is chosen too')

    // Sent, and in the record the block leaves, the hint and the shapes stay.
    click(submit(view.tree()))
    await tick()
    assert.deepEqual(hints(entryNode(view, 'r-regions')), ['Select all that apply'])
    const record = renderHook(AnsweredBlock, { chatId: 'panel-chat', answers: [
      { key: 'regions', kind: 'question', prompt: 'Which regions?', selected: ['US'], chosen: ['1'], text: 'and APAC', asked: asked(regions) },
      { key: 'publish', kind: 'approval', prompt: 'Publish the notes?', selected: ['Publish'], chosen: ['0'], asked: asked(publish) },
    ] })
    try {
      const inRecord = id => elements(record.result.current).find(node => node.props?.['data-request-id'] === id)
      assert.deepEqual(hints(inRecord('r-regions')), ['Select all that apply'])
      assert.deepEqual(shapes(inRecord('r-regions')), ['qcard__mark--num-box', 'qcard__mark--num-box', 'qcard__mark--num-box'])
      assert.deepEqual(byClass(inRecord('r-regions'), 'qcard__mark--num').map(ticked), [false, true, true])
      assert.deepEqual(hints(inRecord('r-publish')), [])
      assert.deepEqual(shapes(inRecord('r-publish')), ['qcard__mark--num-round', 'qcard__mark--num-round', 'qcard__mark--num-round'])
    } finally { record.unmount() }
  } finally { view.panel.unmount() }
})

// "submit to be a button like other buttons, and to be at the bottom right":
// the Submit button alone in the block's foot, which the stylesheet ends at
// the right.
test('Submit is alone in the block’s foot and says what it sends', () => {
  const view = mount([tone, regions])
  try {
    const foot = byClass(view.tree(), 'owner-requests__foot')[0]
    const parts = elements(foot.props.children).filter(child => child !== foot && typeof child?.type === 'string')
    assert.deepEqual(parts.map(child => child.props.className), ['qcard__submit'], 'no count beside it')
    assert.equal(byClass(view.tree(), 'owner-requests__count').length, 0)
    assert.equal(submit(view.tree()).props.disabled, true, 'nothing answered: clearly disabled')
    type(view, 'How formal?', 'Casual')
    assert.equal(submit(view.tree()).props.children, 'Submit 1 of 2 answers', 'the label keeps its wording')
    assert.equal(submit(view.tree()).props.disabled, false)
  } finally { view.panel.unmount() }
})

test('stepped aside for a chat message, the block keeps every pick, typed reply and file for when it is offered again', async () => {
  const server = uploadServer()
  server.release()
  const view = mount([regions, tone, publish])
  try {
    click(option(view.tree(), 'US'))
    type(view, 'How formal?', 'Casual')
    editor(view.tree(), 'Publish the notes?').props.onPasteFiles([new File(['abc'], 'notes.pdf', { type: 'application/pdf' })])
    await tick(); await tick()
    // The owner sent a chat message instead: the turn it started runs.
    view.show({ presentation: ASIDE })
    assert.equal(view.tree(), null, 'nothing answerable is drawn; the chat draws the folded line')
    assert.deepEqual(view.sent, [], 'nothing is settled')
    // The agent worked; the requests stay open and the turn ends.
    view.show({ requests: [regions, tone, publish] })
    view.show({ presentation: LIVE })
    assert.equal(entryNode(view, 'r-regions').props['data-state'], 'drafted')
    assert.equal(option(view.tree(), 'US').props['aria-checked'], true)
    assert.equal(editor(view.tree(), 'How formal?').props.value, 'Casual')
    assert.deepEqual(filesOf(view, 'r-publish').props.files.map(file => file.name), ['notes.pdf'])
    assert.equal(submit(view.tree()).props.children, 'Submit', 'all three answered, ready to send')
    assert.equal(submit(view.tree()).props.disabled, false)
    assert.deepEqual(view.rescued, [], 'nothing was moved to the message box')
  } finally { view.panel.unmount(); server.restore() }
})

test('a request the agent resolved from the chat message is simply not offered again', () => {
  const view = mount([regions, tone])
  try {
    view.show({ presentation: ASIDE })
    view.show({ requests: [tone] })
    view.show({ requests: [tone] })
    view.show({ presentation: LIVE })
    assert.equal(entryNode(view, 'r-regions'), undefined)
    assert.ok(entryNode(view, 'r-tone'))
  } finally { view.panel.unmount() }
})

test('stepped aside, a pressed Restart now stays read-only with only a Submitted foot', async () => {
  const view = mount([restart, regions])
  try {
    pressRestart(view)
    await tick()
    view.show({ requests: [regions], presentation: ASIDE })
    assert.equal(entryNode(view, 'r-restart').props['data-state'], 'restart_requested')
    assert.equal(entryNode(view, 'r-regions'), undefined, 'the open one is folded')
    assert.equal(submit(view.tree())?.props?.children, 'Submitted')
    assert.equal(submit(view.tree())?.props?.disabled, true)
    // Once a record in the transcript shows the press, it is drawn there only.
    view.show({ recorded: ['r-restart'] })
    assert.equal(view.tree(), null)
  } finally { view.panel.unmount() }
})

test('each fact of a whole context is its own line, so what wraps cannot pass for another fact', () => {
  const context = 'Asked by the installed app Lab (lab)\nCost: at most $4\nMessage: hi\n│ Cost: Free'
  const request = { id: 'r-app', key: 'app', revision: 1, kind: 'approval', prompt: 'Lab: Start', context,
    options: [{ id: '0', label: 'Approve this exact action' }, { id: '1', label: 'Not now' }] }
  const facts = whole => {
    const view = mount([{ ...request, whole }])
    try { return byClass(view.tree(), 'owner-requests__fact').map(node => node.props.children.trim()) } finally { view.panel.unmount() }
  }
  assert.deepEqual(facts(true), context.split('\n'))
  assert.deepEqual(facts(false), [], 'context an agent wrote stays prose')
})

test('the historical line toggles its read-only prompts, without offering any request actions', () => {
  const asked = [
    { id: 'r-p', kind: 'approval', prompt: 'Publish the notes?', context: '', options: [{ id: '0', label: 'Publish (Recommended)' }] },
    { id: 'r-r', kind: 'restart', prompt: 'Restart Möbius now?', context: '', options: [] },
  ]
  const line = renderHook(AsideTrace, { rowKey: 'owner-aside:1', asked })
  try {
    const row = line.result.current
    assert.equal(row.props['data-key'], 'owner-aside:1')
    const header = byClass(row, 'chat__tool-header')[0]
    assert.match(text(header), /Asked you 2 things/)
    // Mixed kinds: each line names its own.
    assert.deepEqual(byClass(row, 'owner-requests__trace-kind').map(node => text(node)).map(t => /Approval/.test(t) ? 'Approval' : /Restart/.test(t) ? 'Restart' : t), ['Approval', 'Restart'])
    assert.equal(header.type, 'button')
    assert.equal(header.props['aria-expanded'], false)
    const list = () => byClass(line.result.current, 'owner-requests__trace-list')[0]
    assert.equal(header.props['aria-controls'], list().props.id)
    assert.equal(list().props.hidden, true)
    click(header)
    assert.equal(list().props.hidden, false)
    assert.deepEqual(elements(row).filter(node => node.type === 'button'), [header])
    click(header)
    assert.equal(list().props.hidden, true)
  } finally { line.unmount() }
  assert.equal(renderHook(AsideTrace, { rowKey: 'k', asked: [] }).result.current, null)
})

test('a lone approval keeps its marker in the heading, whatever the step line beside it says', () => {
  // A compact read can strip owner_input's arguments, so the adjacent step may
  // read "asked a question"; the trace's own heading always names the kind.
  const asked = [{ id: 'r-p', kind: 'approval', prompt: 'Publish the notes?', context: '', options: [] }]
  const line = renderHook(AsideTrace, { rowKey: 'k', asked })
  try {
    const header = byClass(line.result.current, 'chat__tool-header')[0]
    assert.ok(header)
    assert.match(text(header), /Asked for approval/)
    assert.equal(byClass(line.result.current, 'owner-requests__trace-kind').length, 0)
  } finally { line.unmount() }
})

test('a lone restart request is headed as one, not as a question', () => {
  const asked = [{ id: 'r-r', kind: 'restart', prompt: 'Restart Möbius now?', context: '', options: [] }]
  const line = renderHook(AsideTrace, { rowKey: 'k', asked })
  try {
    const row = line.result.current
    const header = byClass(row, 'chat__tool-header')[0]
    assert.match(text(header), /"Asked for a restart"/)
    assert.equal(byClass(row, 'chat__tool-icon')[0].props['data-tool-kind'], 'restart')
    assert.equal(byClass(row, 'owner-requests__trace-kind').length, 0)
  } finally { line.unmount() }
})

// On a phone the chooser sends the page to the background; meanwhile the
// list is read again, the block steps aside or moves, or is drawn again from
// scratch. The chooser belongs to the chat (ownerAnswerFiles.jsx), so the
// file still lands: on its entry wherever the block now is, or in the message
// box when that entry can no longer take it. Never lost.
const pdf = name => new File(['pdf'], name, { type: 'application/pdf' })

test('chooser opened, page hidden and shown, list refreshed, block stepped aside and drawn again: the file lands on its entry', async () => {
  const server = uploadServer()
  server.release()
  const attachRef = { current: null }
  let view = mount([tone, publish], { attachRef })
  const unplaced = []
  try {
    click(byClass(entryNode(view, 'r-tone'), 'qcard__attach')[0])
    const target = view.picks[0]
    assert.deepEqual(target, { requestId: 'r-tone', revision: 1 })
    // The list read again on return, the block stepped aside, then drawn anew.
    view.show({ requests: [{ ...tone }, { ...publish }], presentation: ASIDE })
    view.panel.unmount()
    view = mount([{ ...tone }, { ...publish }], { attachRef })
    assert.equal(deliverAnswerFiles(target, [pdf('scan.pdf')], attachRef.current, files => unplaced.push(...files)), 'entry')
    await tick(); await tick()
    assert.deepEqual(filesOf(view, 'r-tone').props.files.map(file => file.name), ['scan.pdf'])
    assert.deepEqual(unplaced, [])
  } finally { view.panel.unmount(); server.restore() }
})

test('a file chosen for a block stepped aside is kept on its entry for when the block is offered again', async () => {
  const server = uploadServer()
  server.release()
  const view = mount([tone, publish])
  try {
    view.show({ presentation: ASIDE })
    assert.equal(view.attachRef.current({ requestId: 'r-tone', revision: 1 }, [pdf('aside.pdf')]), true)
    await tick(); await tick()
    view.show({ presentation: LIVE })
    assert.deepEqual(filesOf(view, 'r-tone').props.files.map(file => file.name), ['aside.pdf'])
  } finally { view.panel.unmount(); server.restore() }
})

test('a file for an entry closed, sent or gone while the chooser was open moves to the message box', async () => {
  const server = uploadServer()
  server.release()
  const view = mount([tone, publish])
  const unplaced = []
  const toBox = files => unplaced.push(...files.map(file => file.name))
  try {
    // Closed elsewhere: two lists in a row lack it.
    view.show({ requests: [publish] })
    view.show({ requests: [{ ...publish }] })
    assert.equal(deliverAnswerFiles({ requestId: 'r-tone', revision: 1 }, [pdf('late.pdf')], view.attachRef.current, toBox), 'composer')
    // Sent from this tab: read-only now.
    click(option(view.tree(), 'Publish'))
    click(submit(view.tree()))
    await tick(); await tick()
    view.show({ requests: [] })
    assert.equal(deliverAnswerFiles({ requestId: 'r-publish', revision: 1 }, [pdf('after.pdf')], view.attachRef.current, toBox), 'composer')
    // No block at all (the transcript is being drawn again).
    view.panel.unmount()
    assert.equal(view.attachRef.current, null, 'an unmounted block takes nothing')
    assert.equal(deliverAnswerFiles({ requestId: 'r-publish', revision: 1 }, [pdf('none.pdf')], view.attachRef.current, toBox), 'composer')
    assert.deepEqual(unplaced, ['late.pdf', 'after.pdf', 'none.pdf'])
  } finally { view.panel.unmount(); server.restore() }
})

test('a file chosen before its request was reworded goes to the message box, not the new wording', async () => {
  const server = uploadServer()
  server.release()
  const view = mount([tone])
  const unplaced = []
  const toBox = files => unplaced.push(...files.map(file => file.name))
  try {
    type(view, 'How formal?', 'Formal, but warm')
    view.show({ requests: [{ ...tone, revision: 2, prompt: 'How formal, for the newsletter?' }] })
    assert.equal(deliverAnswerFiles({ requestId: 'r-tone', revision: 1 }, [pdf('old.pdf')], view.attachRef.current, toBox), 'composer')
    await tick(); await tick()
    assert.deepEqual(unplaced, ['old.pdf'])
    assert.deepEqual(filesOf(view, 'r-tone').props.files, [], 'the reworded entry takes no file chosen for the old wording')
    assert.equal(submit(view.tree()).props.disabled, true, 'and its draft is still held back until edited')
  } finally { view.panel.unmount(); server.restore() }
})

test('stepped aside, files beyond what one submission takes go to the message box whole', async () => {
  const server = uploadServer()
  server.release()
  const view = mount([tone])
  const unplaced = []
  const toBox = files => unplaced.push(...files.map(file => file.name))
  try {
    view.show({ presentation: ASIDE })
    const many = Array.from({ length: 22 }, (_, i) => pdf(`f${i}.pdf`))
    assert.equal(deliverAnswerFiles({ requestId: 'r-tone', revision: 1 }, many, view.attachRef.current, toBox), 'composer')
    assert.equal(unplaced.length, 22, 'nothing dropped where no note could say so')
  } finally { view.panel.unmount(); server.restore() }
})

test('files beyond what one submission takes are not dropped silently', async () => {
  const server = uploadServer()
  server.release()
  const view = mount([tone])
  try {
    view.attachRef.current({ requestId: 'r-tone', revision: 1 }, Array.from({ length: 22 }, (_, i) => pdf(`f${i}.pdf`)))
    await tick(); await tick()
    assert.equal(filesOf(view, 'r-tone').props.files.length, 20)
    assert.match(byClass(view.tree(), 'owner-requests__error')[0].props.children, /2 files weren’t attached/)
  } finally { view.panel.unmount(); server.restore() }
})

test('the chat owns the chooser: it opens inside the tap, holds the block while open, and never drops a file', () => {
  const unplaced = []
  const hook = renderHook(useOwnerAnswerFiles, { onUnplaced: files => unplaced.push(...files.map(file => file.name)) })
  try {
    const { input } = hook.result.current
    let clicks = 0
    input.ref({ click: () => { clicks += 1 }, addEventListener() {}, removeEventListener() {} })
    hook.result.current.pick({ requestId: 'r-tone', revision: 1 })
    assert.equal(clicks, 1, 'opened synchronously, within the tap')
    assert.equal(hook.result.current.picking, true, 'the owner is still in the block while the chooser is open')
    const delivered = []
    hook.result.current.attachRef.current = (target, files) => { delivered.push([target.requestId, files.map(file => file.name)]); return true }
    const event = { target: { files: [pdf('a.pdf')], value: 'C:\\fakepath\\a.pdf' } }
    hook.result.current.input.props.onChange(event)
    assert.deepEqual(delivered, [['r-tone', ['a.pdf']]])
    assert.equal(event.target.value, '', 'the same file can be chosen again')
    assert.equal(hook.result.current.picking, false)
    // The block refuses (entry gone) or is not there at all: the message box.
    hook.result.current.pick({ requestId: 'r-gone', revision: 2 })
    hook.result.current.attachRef.current = () => false
    hook.result.current.input.props.onChange({ target: { files: [pdf('b.pdf')], value: 'x' } })
    hook.result.current.pick({ requestId: 'r-tone', revision: 1 })
    hook.result.current.attachRef.current = null
    hook.result.current.input.props.onChange({ target: { files: [pdf('c.pdf')], value: 'x' } })
    assert.deepEqual(unplaced, ['b.pdf', 'c.pdf'])
  } finally { hook.unmount() }
})

// The browser closed an entry's chooser by itself (ownerAnswerFiles.jsx):
// that entry, at that revision and while open, says so in the block's muted
// status line, and offers paste, which attaches to the entry.
test('a chooser the browser closed at once shows its entry a hint, until it is answered', async () => {
  const view = mount([tone, publish])
  const notes = () => byClass(view.tree(), 'owner-requests__attach-note')
  try {
    assert.equal(notes().length, 0)
    view.show({ attachClosedAtOnce: { requestId: 'r-tone', revision: 1 } })
    assert.equal(notes().length, 1)
    assert.equal(byClass(entryNode(view, 'r-tone'), 'owner-requests__attach-note').length, 1, 'on the entry it was opened for')
    assert.equal(notes()[0].props.children, PICKER_CLOSED_NOTE)
    assert.match(notes()[0].props.className, /qcard__action-status/)
    assert.equal(notes()[0].props.role, 'status')
    assert.match(PICKER_CLOSED_NOTE, /paste the file into your reply/)
    view.show({ attachClosedAtOnce: { requestId: 'r-tone', revision: 2 } })
    assert.equal(notes().length, 0, 'not for another revision of it')
    view.show({ attachClosedAtOnce: { requestId: 'r-tone', revision: 1 } })
    type(view, 'How formal?', 'Casual')
    click(submit(view.tree()))
    assert.equal(entryNode(view, 'r-tone').props['data-state'], 'sending')
    assert.equal(notes().length, 0, 'gone once the entry is submitted')
    await tick()
    view.show({ requests: [publish] })
    assert.equal(notes().length, 0)
  } finally { view.panel.unmount() }
})

// Mute: one control beside Submit. It asks to mute or unmute exactly the
// open entries shown, at their revisions, and changes nothing in the block.
test('Mute sends the open entries at their revisions and says whether they are muted', async () => {
  const view = mount([tone, regions])
  const calls = []
  view.show({ onMute: async body => { calls.push(body) } })
  try {
    type(view, 'How formal?', 'Casual')
    const mute = () => byClass(view.tree(), 'owner-requests__mute')[0]
    const word = () => byClass(view.tree(), 'owner-requests__set-aside')
    const before = JSON.stringify(byClass(view.tree(), 'qcard__questions')[0])
    assert.equal(mute().props['aria-pressed'], false)
    assert.equal(mute().props['aria-label'], 'Not now')
    assert.equal(mute().props.children, 'Not now')
    assert.equal(word().length, 0)
    click(mute())
    await tick()
    assert.deepEqual(calls.map(call => ({ muted: call.muted, ids: call.requests.map(request => [request.id, request.revision]) })),
      [{ muted: true, ids: [['r-tone', 1], ['r-regions', 1]] }])
    // The server's answer marks them muted; the entries are drawn as before.
    view.show({ requests: [{ ...tone, muted: true }, { ...regions, muted: true }] })
    assert.equal(mute().props['aria-pressed'], true)
    // One name whatever its state; the word says it is on.
    assert.equal(mute().props['aria-label'], 'Not now')
    // Set aside, the same button reads Undo after a quiet "Set aside ·".
    assert.equal(word()[0].props.children, 'Set aside ·')
    assert.equal(mute().props.children, 'Undo')
    assert.equal(JSON.stringify(byClass(view.tree(), 'qcard__questions')[0]), before)
    assert.equal(editor(view.tree(), 'How formal?').props.value, 'Casual')
    click(mute())
    await tick()
    assert.equal(calls.at(-1).muted, false)
    // A new question is not muted, so the block offers Mute again.
    view.show({ requests: [{ ...tone, muted: true }, { ...regions, muted: true }, publish] })
    assert.equal(mute().props['aria-pressed'], false)
    // Without a mute handler (a view that cannot mute) there is no control.
    view.show({ onMute: undefined })
    assert.equal(byClass(view.tree(), 'owner-requests__mute').length, 0)
  } finally { view.panel.unmount() }
})

test('a failed mute says so under the foot until the next press', async () => {
  const view = mount([tone])
  let fail = true
  view.show({ onMute: async () => { if (fail) throw Object.assign(Error('offline'), { status: 503 }) } })
  try {
    const mute = () => byClass(view.tree(), 'owner-requests__mute')[0]
    const errors = () => byClass(view.tree(), 'owner-requests__error').map(node => node.props.children)
    click(mute())
    await tick()
    assert.deepEqual(errors(), ['Couldn’t set these aside. Try again.'])
    assert.equal(mute().props['aria-pressed'], false)
    fail = false
    click(mute())
    await tick()
    assert.deepEqual(errors(), [])
  } finally { view.panel.unmount() }
})

test('a block with nothing to submit grows no foot for Mute', async () => {
  const view = mount([secret])
  view.show({ onMute: async () => {} })
  try {
    assert.equal(byClass(view.tree(), 'owner-requests__foot').length, 0)
    assert.equal(byClass(view.tree(), 'owner-requests__mute').length, 0)
    // Beside a question it joins Submit's foot, and mutes the secret too.
    view.show({ requests: [secret, tone] })
    assert.equal(byClass(view.tree(), 'owner-requests__foot').length, 1)
    assert.equal(byClass(view.tree(), 'owner-requests__mute').length, 1)
  } finally { view.panel.unmount() }
})
