// The task the agents in the fake shared chat work on together, as the backend's
// shared_tasks tells it (sharedTaskMounted.test.js). `window.task` is what
// everyone there sees; `window.setTask(changes)` moves it on, `window.taskCalls`
// lists what this page asked of it. `me` is this page's person.
import { json } from './ownerFakeServer.js'

export function fakeTask({ me, moved }) {
  window.task = null
  window.taskCalls = []
  window.setTask = changes => {
    window.task = changes && {
      id: 't-1', task: 'Find a weekend that suits us all, with trains.', by: '@alice', number: 1, limit: 10,
      people: [{ handle: '@sam', state: 'in' }, { handle: '@alice', state: 'in' }],
      turn: { handle: '@alice', doing: 'working' }, you: 'in', your_turn: false, ending: null, ended_by: null,
      ...window.task, ...changes,
    }
    moved?.()
  }
  // `op` on the task: look, stop or answer, as each route takes it.
  return (op, body = {}) => {
    window.taskCalls.push({ op, ...body })
    if (window.taskDown && op !== 'look') return json({ detail: 'Off' }, 502)
    if (op === 'stop') Object.assign(window.task, { ending: 'stopped', ended_by: me, turn: null })
    if (op === 'answer') window.task.you = body.yes ? 'in' : 'out'
    return json({ can: true, task: window.task })
  }
}
