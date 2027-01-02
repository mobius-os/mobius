// What the line above the message box says about the task the agents in a
// shared chat work on together (backend shared_tasks). `task` is its view.

const listed = handles => (handles.length > 1 ? `${handles.slice(0, -1).join(', ')} and ${handles.at(-1)}` : handles[0] || 'someone')

function ended({ ending, ended_by: by, number, limit }) {
  const turns = `${number} ${number === 1 ? 'turn' : 'turns'}`
  if (ending === 'done') return `Finished working together after ${turns}`
  if (ending === 'limit') return `Stopped working together after ${limit} turns, the most there are`
  if (ending === 'stopped') return by ? `${by} stopped working together` : 'Stopped working together'
  if (ending === 'alone') return by ? `Not working together: ${by} isn’t in it` : 'Not working together: nobody joined'
  if (ending === 'away') return `Stopped working together: ${by}’s Möbius didn’t answer`
  return `Stopped working together: ${by}’s agent couldn’t go on`
}

/** `{ text, meta }`: what happens now, and how far it is. */
export function sharedTaskText(task) {
  if (task.ending) return { text: ended(task), meta: '' }
  const meta = `${task.number} of ${task.limit}`
  if (!task.turn) {
    const asked = task.you === 'asked' ? 'you'
      : listed(task.people.filter(person => person.state === 'asked').map(person => person.handle))
    return { text: `Working together · waiting for ${asked} to join`, meta }
  }
  const { handle, doing } = task.turn
  const whose = task.your_turn ? 'your agent' : `${handle}’s agent`
  if (doing === 'asking') return { text: `Working together · ${whose} is asking ${task.your_turn ? 'you' : handle}`, meta }
  if (doing === 'stuck') return { text: `Working together · ${whose} couldn’t go on`, meta }
  return { text: `Working together · ${whose}’s turn`, meta }
}
