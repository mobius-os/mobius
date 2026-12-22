/* Möbius control tools read as owner activities, never raw MCP identifiers,
   whichever provider reported them. */
import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
after(() => vite.close())
const { toolCallLabel, effectiveToolName, toolActivityIcon } = await vite.ssrLoadModule('/src/components/ChatView/toolActivityLabel.js')
const { toolGroupSummary, toolGroupPastSummary } = await vite.ssrLoadModule('/src/components/ChatView/groupBlocks.js')

const tool = (name, input, status = 'done') => ({ type: 'tool', tool: name, input, status })

test('helper tools name the helper for both providers', () => {
  for (const prefix of ['mcp__mobius_control__', 'mobius_control:']) {
    assert.equal(toolCallLabel(tool(`${prefix}spawn_agent`, 'review-auth')), 'Started helper review-auth')
    assert.equal(toolCallLabel(tool(`${prefix}spawn_agent`, 'review-auth', 'running')), 'Starting helper review-auth')
    assert.equal(toolCallLabel(tool(`${prefix}message_agent`, 'review-auth')), 'Messaged helper review-auth')
    assert.equal(toolCallLabel(tool(`${prefix}stop_agent`, 'review-auth')), 'Stopped helper review-auth')
    assert.equal(toolCallLabel(tool(`${prefix}list_agents`, '')), 'Checked helpers')
    assert.equal(toolActivityIcon(effectiveToolName(tool(`${prefix}spawn_agent`, 'x'))), 'agents')
  }
})

test('parallel helpers collapse into one plural line', () => {
  const spawns = ['a', 'b', 'c'].map(n => tool('mcp__mobius_control__spawn_agent', n))
  assert.equal(toolGroupPastSummary(spawns), 'Started helpers')
  assert.equal(toolGroupPastSummary([spawns[0]]), 'Started a helper')
  assert.equal(toolGroupSummary([tool('mobius_control:spawn_agent', 'a', 'running')]), 'Starting a helper')
})

test('other controls read as their activity, not their identifier', () => {
  const cases = [
    ['finish_agent_work', 'outcome=Merged', 'Settled a claim: Merged'],
    ['promote_goal', 'objective=Ship the release', 'Started a Goal: Ship the release'],
    ['declare_wait', 'description=CI passes, condition_owner=GitHub', 'Set a wait: CI passes'],
    ['request_question', "questions=[{'question': 'x'}]", 'Asked you'],
    ['send_agent_message', "recipients=['a'], kind=note, body=Heads up", 'Messaged another chat: Heads up'],
    ['read_agent_message', 'message_id=note-1', 'Read a peer note in full'],
    ['read_work_claim', 'work_key=pr:1, field=outcome', 'Read a claim in full'],
    ['read_more', 'cursor=eyJ0Ijoi', 'Read the rest of a result'],
  ]
  for (const [bare, input, label] of cases) {
    const row = tool(`mcp__mobius_control__${bare}`, input)
    assert.equal(toolCallLabel(row), label)
    assert.doesNotMatch(toolGroupPastSummary([tool('Read', 'a.js'), row]), /mcp__|mobius_control/)
  }
})

test('a restart request row still reads as words, not an identifier', () => {
  assert.equal(toolCallLabel(tool('mcp__mobius_control__request_restart', '')), 'Asked to restart Möbius')
})

test('a Goal update names what it did to the Goal', () => {
  const goal = (input, status) => toolCallLabel(tool('mcp__mobius_control__update_goal', input, status))
  assert.equal(goal("tasks=[{'id': 'a'}]"), 'Updated the plan')
  assert.equal(goal("tasks=[{'id': 'a'}], complete=Verified"), 'Completed the Goal')
  assert.equal(goal('next_action=Run the check'), 'Left the next step')
  assert.equal(goal('', 'running'), 'Reading the plan')
})

test('JSON Goal arguments describe the operation, not a plan read', () => {
  for (const prefix of ['mcp__mobius_control__', 'mobius_control:']) {
    const goal = (args, status = 'done', extra = {}) => toolCallLabel({
      ...tool(`${prefix}update_goal`, JSON.stringify(args, null, 2), status), ...extra,
    })
    assert.equal(goal({ tasks: [{ id: 'activate', status: 'completed' }], complete: 'Verified', finished_claims: ['key'] }), 'Completed the Goal')
    assert.equal(goal({ complete: 'Verified' }, 'running'), 'Completing the Goal')
    assert.equal(goal({ complete: 'Verified' }, 'done', { output_exit_code: 1 }), 'Could not complete the Goal')
    assert.equal(goal({ tasks: [{ id: 'a' }] }), 'Updated the plan')
    assert.equal(goal({ tasks: [{ id: 'a' }] }, 'failed'), 'Could not update the plan')
    assert.equal(goal({ next_action: 'Run the check' }), 'Left the next step')
    assert.equal(goal({}), 'Read the plan')
    assert.equal(goal({ complete: null }), 'Read the plan')
    assert.equal(goal({ next_action: 'Text mentioning complete=Verified' }), 'Left the next step')
  }
})

test('JSON control details preserve the same wording as summarized inputs', () => {
  assert.equal(toolCallLabel(tool('mobius_control:promote_goal', JSON.stringify({ objective: 'Ship the release' }))), 'Started a Goal: Ship the release')
  assert.equal(toolCallLabel(tool('mobius_control:apply_app', JSON.stringify({ source_dir: '/data/apps/notes' }))), 'Applied app notes')
  assert.equal(toolCallLabel(tool('mobius_control:update_goal', 'complete=Verified', 'failed')), 'Could not complete the Goal')
})

test('app and screenshot tools name their target', () => {
  assert.equal(
    toolCallLabel(tool('mobius_control:screenshot', 'route=/shell/?app=4, content_only=True')),
    'Took a screenshot of an app',
  )
  assert.equal(toolCallLabel(tool('mcp__mobius_control__apply_app', 'source_dir=/data/apps/notes')), 'Applied app notes')
  assert.equal(toolCallLabel(tool('mcp__mobius_control__notify_owner', 'title=Ready, body=Built')), 'Notified you: Ready')
  assert.equal(toolActivityIcon(effectiveToolName(tool('mcp__mobius_control__screenshot', ''))), 'image')
})

test('a screenshot names what it captured, never a raw address', () => {
  assert.equal(toolCallLabel(tool('mcp__mobius_control__screenshot', 'app_id=9')), 'Took a screenshot of an app')
  assert.equal(toolCallLabel(tool('mobius_control:screenshot', JSON.stringify({ app_id: 15 }))), 'Took a screenshot of an app')
  assert.equal(toolCallLabel(tool('mcp__mobius_control__screenshot', 'app_id=9', 'running')), 'Taking a screenshot of an app')
  assert.equal(toolCallLabel(tool('mcp__mobius_control__screenshot', '')), 'Took a screenshot')
  assert.equal(toolCallLabel(tool('mcp__mobius_control__screenshot', 'route=/shell/?chat=00000000-0000-4000…, content_only=True')), 'Took a screenshot of a chat')
  assert.equal(toolCallLabel(tool('mcp__mobius_control__screenshot', 'route=/apps/kanban-board/')), 'Took a screenshot of Kanban board')
  assert.equal(toolCallLabel(tool('mcp__mobius_control__screenshot', 'route=/')), 'Took a screenshot of Möbius')
})

test("an installed app's own tool reads as app work, not an identifier", () => {
  const row = tool('mcp__mobius_control__notes_add_entry', 'title=Launch plans')
  assert.equal(toolCallLabel(row), 'Notes add entry: Launch plans')
  assert.equal(toolCallLabel(tool('mcp__mobius_control__search_search', 'query=foo')), 'Search: foo')
  assert.equal(toolGroupPastSummary([row]), 'Used app tools')
})

test('Memory, waits, the plan and friction notes read in plain words', () => {
  const search = tool('mcp__mobius_control__memory_search', 'query=launch plans')
  assert.equal(toolCallLabel(search), 'Searched Memory for launch plans')
  assert.equal(toolCallLabel(tool('mobius_control:memory_read', JSON.stringify({ lookup_id: 'abc', selection: 'all' }))), 'Read Memory notes')
  assert.equal(toolCallLabel(tool('mcp__mobius_control__memory_remember', 'fact=Prefers short replies')), 'Saved to Memory: Prefers short replies')
  assert.equal(toolGroupPastSummary([search]), 'Used Memory')
  assert.equal(toolActivityIcon(effectiveToolName(search)), 'memory')
  assert.equal(toolCallLabel(tool('mobius_control:wait_for_decision', JSON.stringify({ chat_id: 'c', question_id: 'q' }))), 'Set a wait on another chat’s decision')
  assert.equal(toolCallLabel(tool('mobius_control:read_goal', JSON.stringify({ task: 'build' }))), 'Read the plan')
  assert.equal(toolCallLabel(tool('mcp__mobius_control__reflection_log_friction', 'friction=Slow tool')), 'Noted friction for Reflection')
  assert.equal(toolCallLabel(tool('mcp__mobius_control__list_apps', '')), 'Checked apps')
  assert.equal(toolCallLabel(tool('mcp__mobius_control__google_status', '')), 'Checked the Google connection')
  assert.equal(toolCallLabel(tool('TaskStop', 'task_id=b1')), 'Stopped background work')
})

test('a helper call names the helper, never its id or raw arguments', () => {
  assert.equal(toolCallLabel(tool('mobius_control:message_agent', '3b436196-4077-4d8e-b012-79b4f8b1e2eb')), 'Messaged a helper')
  assert.equal(toolCallLabel(tool('mobius_control:spawn_agent', JSON.stringify({ name: 'x', title: 'Reviewing the fix', task: 'long' }))), 'Started a helper: Reviewing the fix')
  assert.equal(toolCallLabel(tool('mobius_control:message_agent', JSON.stringify({ helper: 'review-x', message: 'hi' }))), 'Messaged helper review-x')
})

test('connected services read as the service, never an mcp__ identifier', () => {
  const search = tool('mcp__mobius_connector_4_gmail__search_threads', 'query=subject:invoice newer_than:3d, view=THREAD_VIEW_MINIMAL')
  assert.equal(toolCallLabel(search), 'Searched Gmail for subject:invoice newer_than:3d')
  assert.equal(toolCallLabel(tool('mcp__mobius_connector_4_gmail__send_message', 'draftId=r1')), 'Sent an email')
  assert.equal(toolCallLabel(tool('mcp__mobius_connector_4_gmail__create_draft', 'to=a, subject=Hello', 'running')), 'Drafting an email: Hello')
  assert.equal(toolCallLabel(tool('mobius_connector_5_google_calendar:create_event', JSON.stringify({ summary: 'Dinner' }))), 'Added an event: Dinner')
  assert.equal(toolCallLabel(tool('mcp__mobius_connector_6_google_drive__search_files', 'query=budget')), 'Searched Drive for budget')
  assert.equal(toolCallLabel(tool('mcp__mobius_connector_1_mobbin__search_screens', 'query=onboarding')), 'Mobbin: search screens')
  assert.equal(toolCallLabel(tool('mcp__context7__resolve_library_id', 'libraryName=react')), 'Context7: resolve library id')
  assert.equal(toolGroupPastSummary([search, tool('Bash', 'ls')]), 'Used Gmail, ran a command')
  assert.equal(toolGroupSummary([tool('mcp__mobius_connector_5_google_calendar__list_events', '', 'running')]), 'Using Google Calendar')
  assert.equal(toolActivityIcon(effectiveToolName(search)), 'mail')
  assert.equal(toolActivityIcon(effectiveToolName(tool('mcp__context7__x', ''))), 'connector')
})
