/* The agents in a shared chat work on one task together (backend
   shared_tasks): what the chat says about it, the person's yes for their own
   agent, and picking it for the next message.

   The chat itself is asked, on the Möbius it lives on, by the owner there and
   by a guest's frame. In a chat shared with the owner, her yes and her own
   agent's turns belong to her own Möbius, so there the shell asks through it
   (ReceivedChatPane.jsx); the frame only tells the shell that something moved. */
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import Users from 'lucide-react/dist/esm/icons/users.mjs'
import { jsonOrThrow } from '../../api/client.js'
import { chatShares } from '../../api/chatSharing.js'
import { togetherPicks } from '../../lib/ownAgentPicks.js'
import Button from '../ui/Button.jsx'
import AgentChoice, { OWN, TOGETHER } from './AgentChoice.jsx'
import { sharedTaskText } from './sharedTaskText.js'
import './SharedTask.css'

// How often the chat is asked while they work, and once it said how it ended,
// until that is over too. Before one began, what happens in the chat tells.
const RUNNING_MS = 4_000
const ENDED_MS = 60_000

/** The task as it stands, from `calls` (`look`, `stop`, `answer`, each to a
 * response). `moved` asks again whenever it changes; `poll` keeps asking while
 * one runs. */
export function useSharedTask(id, calls, { moved = null, poll = true, enabled = true } = {}) {
  const queryClient = useQueryClient()
  const callsRef = useRef(calls)
  callsRef.current = calls
  const { data, refetch } = useQuery({
    queryKey: ['shared-task', id],
    queryFn: async () => jsonOrThrow(await callsRef.current.look(), 'Working together'),
    enabled,
    retry: false,
    refetchInterval: query => {
      const task = query.state.data?.task
      return !poll || !task ? false : task.ending ? ENDED_MS : RUNNING_MS
    },
  })
  const last = useRef(moved)
  useEffect(() => {
    if (last.current === moved) return
    last.current = moved
    if (enabled) void refetch({ cancelRefetch: false })
  }, [moved, enabled, refetch])
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState(false)
  useEffect(() => { setFailed(false) }, [data])
  const act = useCallback(async (name, ...args) => {
    setBusy(true)
    setFailed(false)
    try {
      const standing = await jsonOrThrow(await callsRef.current[name](...args), 'Working together')
      queryClient.setQueryData(['shared-task', id], standing)
      return standing.task
    } catch {
      setFailed(true)
      return null
    } finally {
      setBusy(false)
    }
  }, [id, queryClient])
  const task = data?.task || null
  // Whether one can be given: null until the chat has said.
  const can = data ? !!data.can && (!task || !!task.ending) : null
  return { task, can, busy, failed, act }
}

/** One line: what happens now, and Stop for anyone in the chat. */
export function SharedTaskLine({ task, busy, failed, onStop }) {
  const { text, meta } = sharedTaskText(task)
  return (
    <div className="shared-task" role="status">
      <Users size={14} aria-hidden="true" />
      <span className="shared-task__text" title={task.task}>{failed ? 'That didn’t work. Try again.' : text}</span>
      {meta && <span className="shared-task__meta" aria-label={`Turn ${meta}`}>{meta}</span>}
      {!task.ending && <button type="button" className="shared-task__stop" disabled={busy} onClick={() => onStop(task.id)}>Stop</button>}
    </div>
  )
}

/** The question only the person themselves answers: does their agent join?
 * The answer names the task it was given for. */
export function SharedTaskAsk({ task, busy, failed, onAnswer }) {
  const answer = yes => onAnswer({ id: task.id, yes, task: task.task })
  return (
    <section className="shared-task-ask" aria-label="Work together?">
      <p className="shared-task-ask__title">{`${task.by} wants your agent to work on this too`}</p>
      <p className="shared-task-ask__task">{task.task}</p>
      <p className="shared-task-ask__note">
        {`The agents take turns in this chat, ${task.limit} turns in all at most. Yours runs on your subscription and asks you before it shares anything private.`}
      </p>
      {failed && <p className="shared-task-ask__problem" role="alert">That didn’t work. Try again.</p>}
      <div className="shared-task-ask__actions">
        <Button size="sm" disabled={busy} onClick={() => answer(true)}>Let it join</Button>
        <Button size="sm" variant="ghost" disabled={busy} onClick={() => answer(false)}>Not now</Button>
      </div>
    </section>
  )
}

/** Whether the next message in this chat is a task for every agent, while
 * that can be picked. */
export function useTogetherPick(chatId, can) {
  const picked = useSyncExternalStore(togetherPicks.subscribe, () => togetherPicks.has(chatId))
  useEffect(() => { if (picked && can === false) togetherPicks.set(chatId, false) }, [chatId, picked, can])
  return picked && !!can
}

const chatCalls = chatId => ({
  look: () => chatShares.task(chatId),
  stop: id => chatShares.stopTask(chatId, id),
  answer: given => chatShares.answerTask(chatId, given),
})

/** What the chat around this message box says of it: `state` is ChatView's
 * `composerTop` argument. */
export function useChatTask(chatId, state) {
  // The pick ends as the server takes the task.
  const picked = useSyncExternalStore(togetherPicks.subscribe, () => togetherPicks.has(chatId))
  return useSharedTask(chatId, chatCalls(chatId), { moved: `${state.rows}:${state.working}:${picked}` })
}

/** Above the message box of a shared chat, for its owner (`owner`) and for a
 * guest who has it open in a browser and so has no agent of their own. */
export default function SharedChatTop({ chatId, state, owner = false }) {
  const { task, can, busy, failed, act } = useChatTask(chatId, state)
  const together = useTogetherPick(chatId, owner && can)
  const { focus } = state
  return (
    <div className="shared-chat-top">
      {owner && task?.you === 'asked' && !task.ending && (
        <SharedTaskAsk task={task} busy={busy} failed={failed} onAnswer={given => act('answer', given)} />
      )}
      {task && <SharedTaskLine task={task} busy={busy} failed={failed} onStop={id => act('stop', id)} />}
      {owner && can && (
        <AgentChoice
          options={[[OWN, 'Your agent'], [TOGETHER, 'Together']]}
          picked={together ? TOGETHER : OWN}
          onPick={key => { togetherPicks.set(chatId, key === TOGETHER); focus() }}
        />
      )}
    </div>
  )
}
