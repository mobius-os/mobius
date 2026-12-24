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

test('each form of a merged control reads as the tool it replaced, new and historical alike', () => {
  const cases = [
    ['list_agents', 'peers=true', 'list_agent_peers', '', 'Checked other chats'],
    ['declare_wait', JSON.stringify({ decision: { chat_id: 'c', question_id: 'q' } }), 'wait_for_decision', JSON.stringify({ chat_id: 'c', question_id: 'q' }), 'Set a wait on another chat’s decision'],
    ['declare_wait', 'cancel=wait-1', 'cancel_wait', 'wait_id=wait-1', 'Cancelled a wait'],
    ['read_more', 'message_id=note-1', 'read_agent_message', 'message_id=note-1', 'Read a peer note in full'],
    ['read_more', JSON.stringify({ work_key: 'pr:1', field: 'outcome', digest: 'abc' }), 'read_work_claim', 'work_key=pr:1, field=outcome', 'Read a claim in full'],
  ]
  for (const [bare, input, retired, retiredInput, label] of cases) {
    for (const prefix of ['mcp__mobius_control__', 'mobius_control:']) {
      assert.equal(toolCallLabel(tool(`${prefix}${bare}`, input)), label)
      assert.equal(toolCallLabel(tool(`${prefix}${retired}`, retiredInput)), label)
    }
  }
  // The plain forms keep their own wording.
  assert.equal(toolCallLabel(tool('mcp__mobius_control__list_agents', '')), 'Checked helpers')
  assert.equal(toolCallLabel(tool('mcp__mobius_control__list_agents', 'peers=false')), 'Checked helpers')
  assert.equal(toolCallLabel(tool('mcp__mobius_control__declare_wait', 'description=CI passes')), 'Set a wait: CI passes')
  assert.equal(toolCallLabel(tool('mcp__mobius_control__read_more', 'cursor=eyJ0Ijoi')), 'Read the rest of a result')
  // A helper's Goal edits read as plan work, under either name.
  for (const bare of ['update_goal', 'update_goal_tasks']) {
    assert.equal(toolCallLabel(tool(`mcp__mobius_control__${bare}`, "tasks=[{'id': 'a'}]")), 'Updated the plan')
    assert.equal(toolActivityIcon(effectiveToolName(tool(`mobius_control:${bare}`, ''))), 'plan')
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
  assert.equal(toolCallLabel(tool('mcp__mobius_control__screenshot', 'route=/settings/very/long')), 'Took a screenshot of a page')
  assert.equal(toolCallLabel(tool('mcp__mobius_control__screenshot', 'route=/settings/very/long/route-that-the-summary-cut-short-abcdef…')), 'Took a screenshot of a page')
})

test('a screenshot route clipped by the summarizer reads "an app", never a crash or a cut name', () => {
  // tool_summaries.summarize_tool_input's real output for long /apps/ routes:
  // each value is clipped at 60 characters, here inside a percent escape.
  const insideEscape = 'route=/apps/shared-notes-and-weekly-menu-planner-for-home-caf%C3%A…, content_only=True'
  const atPercent = 'route=/apps/shared-notes-and-weekly-menu-planner-for-the-home-caf%…, content_only=True'
  assert.equal(toolCallLabel(tool('mcp__mobius_control__screenshot', insideEscape)), 'Took a screenshot of an app')
  assert.equal(toolCallLabel(tool('mcp__mobius_control__screenshot', atPercent)), 'Took a screenshot of an app')
  // A slug cut short decodes, but is not the app's name.
  assert.equal(toolCallLabel(tool('mcp__mobius_control__screenshot', 'route=/apps/weekly-meal-planner-for-the-whole-family-and-friends-t…')), 'Took a screenshot of an app')
  assert.equal(toolCallLabel(tool('mcp__mobius_control__screenshot', 'route=/apps/bad%E0%A4%A/')), 'Took a screenshot of an app')
  // A clip after the slug keeps its name.
  assert.equal(toolCallLabel(tool('mcp__mobius_control__screenshot', 'route=/apps/caf%C3%A9-menu/?view=week-and-a-very-long-filter-list…')), 'Took a screenshot of Café menu')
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
  // Both providers summarize spawn_agent to the helper's name (the Codex
  // event's input is 'review-x' here); an older saved JSON row reads the same.
  assert.equal(toolCallLabel(tool('mobius_control:spawn_agent', 'review-x')), 'Started helper review-x')
  assert.equal(toolCallLabel(tool('mobius_control:spawn_agent', JSON.stringify({ name: 'review-x', title: 'Reviewing the fix', task: 'long' }))), 'Started helper review-x')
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

test('a failed connector call says it failed, never the outcome it was after', () => {
  // Claude marks a tool error with output_exit_code 1 (claude_events); Codex
  // the same, or a failed status on older rows.
  const failed = (name, input, extra = {}) => ({ ...tool(name, input), output_exit_code: 1, ...extra })
  assert.equal(toolCallLabel(failed('mcp__mobius_connector_4_gmail__send_message', 'draftId=r1, subject=Hello')), 'Gmail: send message failed')
  assert.equal(toolCallLabel(failed('mobius_connector_5_google_calendar:delete_event', JSON.stringify({ eventId: 'e1' }))), 'Google Calendar: delete event failed')
  assert.equal(toolCallLabel(failed('mcp__mobius_connector_6_google_drive__share_file', 'fileId=f1')), 'Google Drive: share file failed')
  assert.equal(toolCallLabel(failed('mcp__mobius_connector_1_mobbin__save_content', 'id=1')), 'Mobbin: save content failed')
  assert.equal(toolCallLabel({ ...tool('mcp__mobius_connector_4_gmail__reply', 'x=1'), status: 'failed' }), 'Gmail: reply failed')
  // Success and a still-running call keep their plain wording.
  assert.equal(toolCallLabel({ ...tool('mcp__mobius_connector_4_gmail__send_message', 'subject=Hello'), output_exit_code: 0 }), 'Sent an email: Hello')
  assert.equal(toolCallLabel(tool('mcp__mobius_connector_4_gmail__send_message', 'subject=Hello', 'running')), 'Sending an email: Hello')
})

test('an app tool reached through app_tool reads as that tool', () => {
  const args = { fact: 'Prefers short replies' }
  const direct = tool('mobius_control:memory_remember', JSON.stringify(args))
  const wrapped = tool('mobius_control:app_tool', JSON.stringify({ tool: 'memory_remember', arguments: args }))
  assert.equal(toolCallLabel(wrapped), toolCallLabel(direct))
  assert.equal(effectiveToolName(wrapped), effectiveToolName(direct))
  assert.equal(effectiveToolName(tool('mobius_control:app_tool', '')), 'AppTool')
})

test('a call that only read a tool on demand never claims the tool ran', () => {
  const appTool = (args, status) => tool('mobius_control:app_tool', JSON.stringify(args), status)
  assert.equal(toolCallLabel(appTool({ tool: 'memory_remember' })), 'Read how to use Memory remember')
  assert.equal(toolCallLabel(appTool({ tool: 'memory_remember' }, 'running')), 'Reading how to use Memory remember')
  assert.equal(toolCallLabel(appTool({ tool: 'memory_remember', arguments: {} })), 'Memory remember')
  assert.equal(toolCallLabel(tool('mcp__mobius_control__app_tool', 'tool=memory_remember, arguments={}')), 'Memory remember')
  assert.equal(toolCallLabel(appTool({ tool: 'memory_remember', arguments: { fact: 'Likes tea' } })), 'Saved to Memory: Likes tea')
  assert.equal(toolCallLabel(tool('mobius_control:memory_search', '{}')), 'Searched Memory')

  for (const input of ['', '{}']) {
    assert.equal(toolCallLabel(tool('mobius_connector_4_gmail:send_message', input)), 'Gmail: send message')
    assert.equal(toolCallLabel(tool('mcp__mobius_connector_4_gmail__create_draft', input)), 'Gmail: create draft')
    assert.equal(toolCallLabel(tool('mobius_connector_4_gmail:list_labels', input)), 'Checked Gmail labels')
  }
  assert.equal(toolCallLabel(tool('mobius_connector_4_gmail:tool_instructions', '{"tools":["reply"]}')), 'Read Gmail tool instructions')
  // Compact history keeps no input, which is not an empty call.
  assert.equal(toolCallLabel({ type: 'tool', status: 'done', tool: 'mcp__mobius_connector_4_gmail__send_message' }), 'Sent an email')
})

test('a failed control or app call says it failed, never the outcome it was after', () => {
  const remember = JSON.stringify({ fact: 'Likes tea' })
  const wrapped = JSON.stringify({ tool: 'memory_remember', arguments: { fact: 'Likes tea' } })
  for (const failure of [{ status: 'failed' }, { output_exit_code: 1 }, { output: JSON.stringify({ isError: true }) }]) {
    const failed = (name, input) => toolCallLabel({ ...tool(name, input), ...failure })
    assert.equal(failed('mobius_control:memory_remember', remember), 'Saving to Memory failed')
    assert.equal(failed('mobius_control:app_tool', wrapped), 'Saving to Memory failed')
    assert.equal(failed('mobius_control:app_tool', JSON.stringify({ tool: 'memory_remember' })), 'Memory remember failed')
    assert.equal(failed('mcp__mobius_control__memory_search', 'query=launch'), 'Searching Memory failed')
    assert.equal(failed('mcp__mobius_control__screenshot', 'route=/'), 'Taking a screenshot failed')
    assert.equal(failed('mcp__mobius_control__notes_add_entry', 'title=Plans'), 'Notes add entry failed')
    assert.equal(failed('mcp__mobius_connector_4_gmail__send_message', 'subject=Hello'), 'Gmail: send message failed')
  }
})
