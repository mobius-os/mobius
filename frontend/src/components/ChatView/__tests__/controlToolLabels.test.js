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
    'Took a screenshot of /shell/?app=4',
  )
  assert.equal(toolCallLabel(tool('mcp__mobius_control__apply_app', 'source_dir=/data/apps/notes')), 'Applied app notes')
  assert.equal(toolCallLabel(tool('mcp__mobius_control__notify_owner', 'title=Ready, body=Built')), 'Notified you: Ready')
  assert.equal(toolActivityIcon(effectiveToolName(tool('mcp__mobius_control__screenshot', ''))), 'image')
})

test('a screenshot taken by app id names the app instead of ending at "of"', () => {
  assert.equal(toolCallLabel(tool('mcp__mobius_control__screenshot', 'app_id=9')), 'Took a screenshot of app 9')
  assert.equal(toolCallLabel(tool('mobius_control:screenshot', JSON.stringify({ app_id: 15 }))), 'Took a screenshot of app 15')
  assert.equal(toolCallLabel(tool('mcp__mobius_control__screenshot', 'app_id=9', 'running')), 'Taking a screenshot of app 9')
  assert.equal(toolCallLabel(tool('mcp__mobius_control__screenshot', '')), 'Took a screenshot')
})

test("an installed app's own tool reads as app work, not an identifier", () => {
  const row = tool('mcp__mobius_control__memory_search', 'prompt=launch plans, limit=5')
  assert.equal(toolCallLabel(row), 'Memory search: launch plans')
  assert.equal(toolGroupPastSummary([row]), 'Used app tools')
})

test('an app tool reached through app_tool reads as that tool', () => {
  const args = { fact: 'Prefers short replies' }
  const direct = tool('mobius_control:memory_remember', JSON.stringify(args))
  const wrapped = tool('mobius_control:app_tool', JSON.stringify({ tool: 'memory_remember', arguments: args }))
  assert.equal(toolCallLabel(wrapped), toolCallLabel(direct))
  assert.equal(effectiveToolName(wrapped), effectiveToolName(direct))
  assert.equal(effectiveToolName(tool('mobius_control:app_tool', '')), 'AppTool')
})
