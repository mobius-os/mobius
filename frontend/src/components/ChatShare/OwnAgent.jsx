/* The owner's own agent inside a chat someone shared with her.

   Her agent works in a hidden chat of her own Möbius that belongs to the
   shared one (backend own_agent_chats). This draws that chat, from her own
   Möbius, behind the frame that shows the shared one: always its composer,
   and its steps, questions and approvals in the lower part while there are
   any to see. What she asks and each reply that completed reach the shared
   chat through her server; one she stops stays here. The frame only ever asks
   to switch, or to look at the task the agents there work on together
   (lib/chatEmbed.js, SharedTask.jsx): it cannot start her agent, and nothing of
   this is sent to it. */
import { useCallback, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import ChevronDown from 'lucide-react/dist/esm/icons/chevron-down.mjs'
import { jsonOrThrow } from '../../api/client.js'
import { chatInvites } from '../../api/chatSharing.js'
import { isEmbedMessage, OWN_AGENT, OWN_AGENT_DRAFT, PICK_OWN_AGENT, READY, SHARED_TASK } from '../../lib/chatEmbed.js'
import { RECEIVED_CHATS_KEY } from '../../lib/receivedChats.js'
import { isTouchPrimary } from '../../lib/pointerPrimary.js'
import { ownAgentPicks, togetherPicks } from '../../lib/ownAgentPicks.js'
import AgentChoice, { OWN, receivedOptions, THEIRS, TOGETHER } from './AgentChoice.jsx'
import { SharedTaskLine, useTogetherPick } from './SharedTask.jsx'

// How long a finished answer stays in the steps before they fold: by then it
// is in the shared chat above.
const FOLD_AFTER_MS = 2000
const MAX_DRAFT_CHARS = 20_000

/** Whom this chat's messages are for, and the talk with the frame about it.
 * `frame` is a ref to the frame's handle (runtime/chat.js), null while there
 * is none. */
export function useOwnAgent(invite, frame) {
  const queryClient = useQueryClient()
  const inviteId = invite?.id || null
  const chatId = invite?.agent_chat_id || null
  const picked = useSyncExternalStore(ownAgentPicks.subscribe, () => ownAgentPicks.has(inviteId))
  const [opening, setOpening] = useState(false)
  const [failed, setFailed] = useState(false)
  const shown = picked && !!chatId
  // Once shown, her agent's chat stays drawn, so switching back is at once.
  const [kept, setKept] = useState(shown)
  if (shown && !kept) setKept(true)
  // What the frame's composer held when this one took its place, whatever
  // made it (the choice, a notification): taken once each time, so nothing in
  // the frame can put words in this composer at another time.
  const takesDraft = useRef(false)
  useEffect(() => { takesDraft.current = shown }, [shown])
  const [draft, setDraft] = useState('')
  // Counts the times she chose it and no words came along: the cursor follows
  // those. Words from the frame she sees before she clicks in, so the frame
  // can't slip its own under an Enter she presses while writing there.
  const [switches, setSwitches] = useState(0)
  const chosen = useRef(false)
  const picking = useRef(false)
  // Counts the times the frame said the task there moved.
  const [taskMoved, setTaskMoved] = useState(0)
  const state = useRef(null)
  state.current = { picked: shown, opening, failed }

  const tell = useCallback((more = {}) => {
    const { iframe, instanceId } = frame.current || {}
    iframe?.contentWindow?.postMessage({ type: OWN_AGENT, instanceId, ...state.current, ...more }, '*')
  }, [frame])
  useEffect(() => { tell() }, [tell, shown, opening, failed])

  // With `together`, the next message to her agent is a task for all of them.
  const pick = useCallback(async ({ together = false } = {}) => {
    if (picking.current || (chatId && ownAgentPicks.has(inviteId))) return
    setFailed(false)
    let agentChat = chatId
    if (!chatId) {
      picking.current = true
      setOpening(true)
      try {
        const made = await jsonOrThrow(await chatInvites.agentChat(inviteId), 'Your agent:')
        agentChat = made.chat_id
        queryClient.setQueryData(RECEIVED_CHATS_KEY, data => (data ? {
          ...data, shared_with_me: (data.shared_with_me || []).map(row => (
            row.id === inviteId ? { ...row, agent_chat_id: made.chat_id } : row
          )),
        } : data))
      } catch {
        setFailed(true)
        return
      } finally {
        picking.current = false
        setOpening(false)
      }
      if (ownAgentPicks.has(inviteId)) return
    }
    chosen.current = true
    togetherPicks.set(agentChat, together)
    ownAgentPicks.set(inviteId, true)
  }, [chatId, inviteId, queryClient])

  const drop = useCallback(text => {
    ownAgentPicks.set(inviteId, false)
    if (text) tell({ picked: false, draft: text })
    if (!isTouchPrimary()) frame.current?.iframe?.focus()
  }, [frame, inviteId, tell])

  useEffect(() => {
    function onMessage(event) {
      const handle = frame.current
      if (!handle || !isEmbedMessage(event, {
        origins: ['null', window.location.origin],
        expectedSource: handle.iframe?.contentWindow,
        instanceId: handle.instanceId,
      })) return
      const { type, draft: text } = event.data
      if (type === READY) tell()
      else if (type === PICK_OWN_AGENT) void pick({ together: event.data.together === true })
      else if (type === SHARED_TASK) setTaskMoved(count => count + 1)
      else if (type === OWN_AGENT_DRAFT && takesDraft.current) {
        const byChoice = chosen.current
        takesDraft.current = chosen.current = false
        if (typeof text === 'string' && text) {
          // A frame that waited until she writes here: no Enter sends its words.
          if (document.activeElement?.closest('.own-agent')) document.activeElement.blur()
          setDraft(text.slice(0, MAX_DRAFT_CHARS))
        } else if (byChoice) setSwitches(count => count + 1)
      }
    }
    window.addEventListener('message', onMessage)
    return () => window.removeEventListener('message', onMessage)
  }, [frame, pick, tell])

  // Her agent's steps show by themselves while it works or needs her, and fold
  // once its answer is in the chat; one that failed or that she stopped never
  // gets there, so they stay. Her own press wins until that changes.
  const unposted = !!invite?.agent_unposted
  const [{ working, waiting }, setActivity] = useState({})
  const brokeOff = !!invite?.agent_broke_off && !working
  const [open, setOpen] = useState(false)
  const wasBusy = useRef(false)
  const busy = working || waiting || brokeOff || unposted
  useEffect(() => {
    if (busy) {
      wasBusy.current = true
      setOpen(true)
      return undefined
    }
    if (!wasBusy.current) return undefined
    const timer = setTimeout(() => {
      wasBusy.current = false
      setOpen(false)
    }, FOLD_AFTER_MS)
    return () => clearTimeout(timer)
  }, [busy, working, waiting, brokeOff])
  const toggle = useCallback(() => setOpen(value => !value), [])

  const draftTaken = useCallback(() => setDraft(''), [])
  return {
    chatId, shown, kept: kept && !!chatId, switches, draft, draftTaken, pick, drop, taskMoved,
    open, waiting, unposted, brokeOff, toggle, setActivity,
  }
}

/** The pane's class for what of it shows (ReceivedChats.css). */
export function ownAgentClass({ shown, open, waiting }) {
  if (!shown) return ''
  return ` received-chat--own${open ? ` received-chat--steps${waiting ? ' received-chat--asked' : ''}` : ''}`
}

/** The row above her agent's message box. It follows what the chat below is
 * doing (`state`, from ChatView's `composerTop`) and tells its host. */
function OwnComposerTop({ state, own, shared, paneRef, sharer }) {
  const { switches, draft, draftTaken, drop, open, unposted, brokeOff, toggle, setActivity } = own
  const { working, waiting, started, takeText, addText, focus } = state
  const rowRef = useRef(null)
  useEffect(() => { setActivity({ working, waiting }) }, [setActivity, working, waiting])
  // The space this chat's foot takes at the pane's bottom, which grows with a
  // long draft, waiting messages or a wait card: the frame above ends there.
  useLayoutEffect(() => {
    const foot = rowRef.current?.closest('.chat__foot')
    const chat = foot?.offsetParent
    if (!chat) return undefined
    const sizes = new ResizeObserver(() => {
      if (foot.offsetHeight) paneRef.current?.style.setProperty('--own-foot', `${chat.clientHeight - foot.offsetTop}px`)
    })
    sizes.observe(foot)
    sizes.observe(chat)
    return () => sizes.disconnect()
  }, [paneRef])
  useEffect(() => { if (switches && !isTouchPrimary()) focus() }, [switches, focus])
  useEffect(() => {
    if (!draft) return
    addText(draft)
    draftTaken()
  }, [draft, addText, draftTaken])
  const { task, can, busy, failed, stop } = shared
  const together = useTogetherPick(own.chatId, can)
  return (
    <div ref={rowRef} className="own-agent__top">
      {task && <SharedTaskLine task={task} busy={busy} failed={failed} onStop={stop} />}
      <p className="own-agent__note" role="status">
        {unposted ? 'Not in the chat yet. Trying again.'
          : brokeOff ? 'It didn’t finish, so its answer isn’t in the chat.'
            : 'Everyone here reads what you ask, its notes and its answer.'}
      </p>
      <AgentChoice
        options={receivedOptions(sharer, can)}
        picked={together ? TOGETHER : OWN}
        onPick={key => {
          togetherPicks.set(own.chatId, key === TOGETHER)
          if (key === THEIRS) drop(takeText())
          else focus()
        }}
      >
        {started && (
          <button type="button" className="agent-choice__steps" aria-expanded={open} title="Only you see them" onClick={toggle}>
            Steps<ChevronDown size={14} aria-hidden="true" />
          </button>
        )}
      </AgentChoice>
    </div>
  )
}

/** Her agent's chat, drawn by `renderChat(chatId, { active, composerTop })`
 * (Shell.jsx). It fills the pane `paneRef` behind the frame, which leaves it
 * the room below (`ownAgentClass`, `--own-foot`). `own` is `useOwnAgent`'s,
 * `shared` the task there and `stop` (ReceivedChatPane.jsx). */
export default function OwnAgent({ own, shared, active, sharer, paneRef, renderChat }) {
  // The chat view keeps its drawing until one of these changes.
  const { chatId, switches, draft, draftTaken, drop, open, unposted, brokeOff, toggle, setActivity } = own
  const composerTop = useCallback(state => (
    <OwnComposerTop
      state={state}
      own={{ chatId, switches, draft, draftTaken, drop, open, unposted, brokeOff, toggle, setActivity }}
      shared={shared}
      paneRef={paneRef}
      sharer={sharer}
    />
  ), [chatId, switches, draft, draftTaken, drop, open, unposted, brokeOff, toggle, setActivity, shared, paneRef, sharer])
  return (
    <div className="own-agent" inert={!own.shown || undefined} aria-hidden={!own.shown || undefined}>
      {renderChat(chatId, { active: active && own.shown, composerTop })}
      {open && <p className="own-agent__label">Only you see the steps and what it asks you</p>}
    </div>
  )
}
