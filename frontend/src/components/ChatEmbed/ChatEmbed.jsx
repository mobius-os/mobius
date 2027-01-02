import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import ChatView from '../ChatView/ChatView.jsx'
import ErrorBoundary from '../ErrorBoundary/ErrorBoundary.jsx'
import {
  apiUrl,
  clearEphemeralAuthSession,
  setEphemeralAuthSession,
  setRemoteChatApiRoot,
} from '../../api/client.js'
import { applyThemeToDom } from '../../lib/themeService.js'
import { handoffEmbedBootstrap } from '../../lib/chatEmbedBootstrap.js'
import { installFrameShellShortcuts } from '../../lib/frameShellShortcuts.js'
import {
  INIT, GUIDANCE, DESKTOP, READY, MESSAGE_SENT, TURN_DONE, ERROR, AUTH_EXPIRING,
  BOOTSTRAP_READY,
  CONTEXT_REQUEST, CONTEXT_RESPONSE, CONTEXT_RESPONSE_TIMEOUT_MS,
  PICK_OWN_AGENT, OWN_AGENT, OWN_AGENT_DRAFT, SHARED_TASK,
  isEmbedMessage, isProjectChatInstance, isReceivedChatInstance, isShellChatInstance, retainEmbedSessionAfterExchangeFailure, sanitizeEmbedGuidance,
  whenFrameHasFocus,
} from '../../lib/chatEmbed.js'
import { isTouchPrimary } from '../../lib/pointerPrimary.js'
import { DESKTOP_DENSITY_CLASS } from '../../lib/desktopDensity.js'
import { followDesktopBreakpoint } from '../../lib/followDesktopBreakpoint.js'
import {
  EMPTY_TURN_DONE_GATE,
  advanceTurnDoneGate,
} from '../../lib/chatRunSignal.js'
import { OWNER_VIEWER } from '../ChatView/chatPeople.js'
import AgentChoice, { OWN, receivedOptions, THEIRS, TOGETHER } from '../ChatShare/AgentChoice.jsx'
import SharedChatTop, { SharedTaskLine, useChatTask } from '../ChatShare/SharedTask.jsx'
import './ChatEmbed.css'

// A handle as the directory writes it (@ and up to 40 letters, digits, dots,
// dashes or underscores), or '' for anything else.
function guestHandle(value) {
  return typeof value === 'string' && /^@[A-Za-z0-9._-]{1,40}$/.test(value) ? value : ''
}

// In a chat shared with the owner, above the message box: whom she writes to.
// `own` is the shell's last word on her own agent (lib/chatEmbed.js OWN_AGENT);
// once she writes to it, this composer steps aside and hands over its draft.
// The agents' task there it shows like the chat, and tells the shell of it.
function ReceivedComposerTop({ chatId, state, theirs, own, onPick, onDraft, onTaskMoved, draftTaken }) {
  const { takeText, addText, focus } = state
  const { task, can, busy, failed, act } = useChatTask(chatId, state)
  const moved = task ? `${task.id}:${task.number}:${task.turn?.doing}:${task.you}:${task.ending}` : ''
  const lastMoved = useRef('')
  useEffect(() => {
    if (lastMoved.current === moved) return
    lastMoved.current = moved
    onTaskMoved()
  }, [moved, onTaskMoved])
  const takeTextRef = useRef(takeText)
  takeTextRef.current = takeText
  useEffect(() => {
    if (own.picked) onDraft(takeTextRef.current())
  }, [own.picked, onDraft])
  // Back here, the cursor comes along as the shell hands this frame focus.
  const steppedAside = useRef(false)
  useEffect(() => {
    if (steppedAside.current && !own.picked && !isTouchPrimary()) whenFrameHasFocus(focus)
    steppedAside.current = own.picked
  }, [own.picked, focus])
  useEffect(() => {
    if (!own.draft) return
    addText(own.draft)
    draftTaken()
  }, [own.draft, addText, draftTaken])
  return <>
    {task && <SharedTaskLine task={task} busy={busy} failed={failed} onStop={id => act('stop', id)} />}
    <AgentChoice
      options={receivedOptions(theirs, can)}
      picked={own.picked ? OWN : THEIRS}
      busy={own.opening}
      onPick={key => onPick(key === TOGETHER)}
    >
      {own.failed && <span className="agent-choice__note" role="status">Couldn’t open it</span>}
    </AgentChoice>
  </>
}

const NOT_OWN_AGENT = Object.freeze({ picked: false, opening: false, failed: false, draft: '' })

// This document is intentionally inert after navigation. The opaque outer app
// sandbox propagates inward, so it cannot read owner localStorage and does not
// mount ChatView until a one-use server capability has been exchanged. Source,
// null-origin and correlation checks below are browser routing guards only;
// authorization is the server-verified capability/session.
export default function ChatEmbed() {
  const [authorized, setAuthorized] = useState(false)
  const [chatId, setChatId] = useState(null)
  const [picker, setPicker] = useState(true)
  const [quickActions, setQuickActions] = useState(null)
  const [guidance, setGuidance] = useState(null)
  // A project's chat looks like the owner's project chats (lib/chatEmbed.js
  // `isProjectChatInstance`), new-chat greeting included.
  const [projectChat, setProjectChat] = useState(false)
  // A chat the shell shows as its own (`isShellChatInstance`) reads at the
  // desktop density and sizes of the shell around it.
  const [shellChat, setShellChat] = useState(false)
  // A chat shared with the owner, in the shell: she may also ask her own agent.
  const [receivedChat, setReceivedChat] = useState(false)
  const [ownAgent, setOwnAgent] = useState(NOT_OWN_AGENT)
  // The window around such a chat decides desktop, not this frame's own
  // width (INIT's `desktop`, then DESKTOP); null until the page has said.
  const [parentDesktop, setParentDesktop] = useState(null)
  // What the server-verified session may do: a reader (someone else's shared
  // project chat) may not send; a project member's own chat they pay for may
  // also be condensed and moved to another provider (chat:lifecycle).
  const [operations, setOperations] = useState([])
  // Who is looking, for a shared chat's author labels: a guest of someone's
  // shared chat names their own @handle (the session's, else INIT's
  // `viewerHandle`, which only chooses which bubbles sit on the right).
  const [viewer, setViewer] = useState(OWNER_VIEWER)
  // A project's New chat asks for the cursor in its composer (INIT's `focus`).
  const [composerRequest, setComposerRequest] = useState(null)
  const authorizedRef = useRef(false)
  const parentRef = useRef(typeof window !== 'undefined' ? window.parent : null)
  const instanceIdRef = useRef(null)
  const chatIdRef = useRef(null)
  const exchangeRef = useRef({ capability: null, promise: null })
  const latestAuthorizationIdRef = useRef(null)
  const refreshTimerRef = useRef(null)
  const contextNonceRef = useRef(0)
  const pendingContextResolversRef = useRef(new Map())
  const turnDoneGateRef = useRef(EMPTY_TURN_DONE_GATE)

  // Shell shortcuts keep working while the owner types in the embedded chat.
  useEffect(() => installFrameShellShortcuts(), [])

  function postToParent(type, extra) {
    const target = parentRef.current
    if (!target || target === window || !instanceIdRef.current) return
    // Opaque targets cannot be named as a postMessage targetOrigin. The exact
    // WindowProxy + instance id constrain in-browser routing; neither is auth.
    target.postMessage({
      type,
      instanceId: instanceIdRef.current,
      chatId: chatIdRef.current,
      ...extra,
    }, '*')
  }

  const armTurnDone = useCallback(() => {
    turnDoneGateRef.current = advanceTurnDoneGate(
      turnDoneGateRef.current, 'message_started',
    ).gate
  }, [])

  const notifyTurnDone = useCallback(({ continues = false } = {}) => {
    const result = advanceTurnDoneGate(
      turnDoneGateRef.current,
      continues ? 'stream_continues' : 'stream_finished',
    )
    turnDoneGateRef.current = result.gate
    if (result.emit) postToParent(TURN_DONE)
  }, [])

  const handleExternalRunEvent = useCallback((eventType) => {
    const result = advanceTurnDoneGate(turnDoneGateRef.current, eventType)
    turnDoneGateRef.current = result.gate
    if (result.emit) postToParent(TURN_DONE)
  }, [])

  const getContext = useCallback(() => {
    const target = parentRef.current
    if (!target || target === window || !instanceIdRef.current) {
      return Promise.resolve(null)
    }
    const nonce = `ctx-${++contextNonceRef.current}-${Date.now()}`
    return new Promise((resolve) => {
      const timer = setTimeout(() => {
        pendingContextResolversRef.current.delete(nonce)
        resolve(null)
      }, CONTEXT_RESPONSE_TIMEOUT_MS)
      pendingContextResolversRef.current.set(nonce, (context) => {
        clearTimeout(timer)
        resolve(context)
      })
      target.postMessage({
        type: CONTEXT_REQUEST,
        instanceId: instanceIdRef.current,
        nonce,
      }, '*')
    })
  }, [])

  useEffect(() => {
    try { document.getElementById('splash')?.remove() } catch {}

    async function establish(msg) {
      const capability = msg.bootstrapCapability
      const authorizationId = msg.authorizationId
      if (
        typeof capability !== 'string'
        || capability.length < 32
        || typeof authorizationId !== 'string'
        || authorizationId.length < 8
        || typeof msg.chatId !== 'string'
        || typeof msg.instanceId !== 'string'
      ) return
      if (exchangeRef.current.capability === capability) {
        await exchangeRef.current.promise
        return
      }
      if (
        authorizedRef.current
        && (msg.chatId !== chatIdRef.current || msg.instanceId !== instanceIdRef.current)
      ) return

      // A chat in a remote project: every call goes through this Möbius to
      // the project's host (routes/remote_project_chats). Its signed key is
      // only ever given to this Möbius's owner, so a root from anyone else
      // reaches nothing.
      if (msg.apiRoot !== undefined) {
        try { setRemoteChatApiRoot(msg.apiRoot) } catch { return }
      }
      latestAuthorizationIdRef.current = authorizationId
      instanceIdRef.current = msg.instanceId
      const exchange = (async () => {
        const response = await fetch(apiUrl('/api/app-chat-embeds/session'), {
          method: 'POST',
          headers: {
            Authorization: `Bearer ${capability}`,
            'Content-Type': 'application/json',
          },
          body: JSON.stringify({ instance_id: msg.instanceId }),
        })
        if (!response.ok) throw new Error(`authorization failed (${response.status})`)
        const session = await response.json()
        if (
          session.chat_id !== msg.chatId
          || session.instance_id !== msg.instanceId
          || !['participant', 'reader', 'guest'].includes(session.role)
        ) throw new Error('authorization response mismatch')
        // A parent acknowledgement timeout may already have started a newer
        // one-use exchange. Never let a late response overwrite that newer
        // in-memory handoff; the server independently enforces grant order.
        if (latestAuthorizationIdRef.current !== authorizationId) return

        // The old same-origin renderer loaded /api/theme with the app token.
        // The stronger contract keeps generic APIs closed: the verified
        // exchange returns the already-app-visible theme and we apply it only
        // after the exact chat/instance/role checks above have succeeded.
        if (session.theme?.css) {
          applyThemeToDom(
            session.theme.css,
            session.theme.bg,
            session.theme.mode,
            { animate: false },
          )
        }

        setEphemeralAuthSession(session.token, msg.instanceId)
        setOperations(Array.isArray(session.operations) ? session.operations : [])
        setViewer(session.role === 'guest'
          ? { role: 'guest', handle: guestHandle(session.handle) || guestHandle(msg.viewerHandle),
            ownerHandle: guestHandle(session.owner_handle) }
          : OWNER_VIEWER)
        chatIdRef.current = session.chat_id
        setChatId(session.chat_id)
        setPicker(typeof msg.picker === 'boolean' ? msg.picker : true)
        setProjectChat(isProjectChatInstance(msg.instanceId))
        setShellChat(isShellChatInstance(msg.instanceId))
        setReceivedChat(isReceivedChatInstance(msg.instanceId))
        if (typeof msg.desktop === 'boolean') setParentDesktop(msg.desktop)
        setQuickActions(Array.isArray(msg.quickActions) ? msg.quickActions : null)
        // INIT seeds guidance for a new document. A later session refresh must
        // not replay the older INIT value over a newer live GUIDANCE message
        // that arrived while its network exchange was in flight.
        if (!authorizedRef.current) {
          setGuidance(sanitizeEmbedGuidance(msg.guidance))
          if (msg.focus === true && isProjectChatInstance(msg.instanceId)) {
            whenFrameHasFocus(() => setComposerRequest({ token: 1, chatId: session.chat_id, focus: true }))
          }
        }
        setAuthorized(true)
        authorizedRef.current = true

        if (refreshTimerRef.current) clearTimeout(refreshTimerRef.current)
        const expiry = Date.parse(session.expires_at)
        const delay = Number.isFinite(expiry)
          ? Math.max(1000, expiry - Date.now() - 2 * 60 * 1000)
          : 10 * 60 * 1000
        refreshTimerRef.current = setTimeout(() => postToParent(AUTH_EXPIRING), delay)
        postToParent(READY, { authorizationId })
      })().catch((error) => {
        if (latestAuthorizationIdRef.current !== authorizationId) return
        const retainExisting = retainEmbedSessionAfterExchangeFailure(
          authorizedRef.current,
        )
        if (!retainExisting) {
          clearEphemeralAuthSession()
          authorizedRef.current = false
          setAuthorized(false)
        }
        postToParent(ERROR, {
          phase: 'authorization',
          authorizationId,
          refresh: retainExisting,
          error: error.message || 'authorization failed',
        })
      })
      exchangeRef.current = { capability, promise: exchange }
      await exchange
    }

    function onMessage(event) {
      if (!isEmbedMessage(event, {
        origins: ['null', window.location.origin],
        expectedSource: parentRef.current,
      })) return
      const msg = event.data
      if (msg.type === INIT) {
        establish(msg).catch(() => {})
        return
      }
      if (msg.type === DESKTOP) {
        if (msg.instanceId === instanceIdRef.current && typeof msg.desktop === 'boolean') {
          setParentDesktop(msg.desktop)
        }
        return
      }
      if (msg.type === OWN_AGENT) {
        if (msg.instanceId === instanceIdRef.current) {
          setOwnAgent(current => ({
            picked: msg.picked === true,
            opening: msg.opening === true,
            failed: msg.failed === true,
            draft: typeof msg.draft === 'string' ? msg.draft : current.draft,
          }))
        }
        return
      }
      if (msg.type === GUIDANCE) {
        if (
          authorizedRef.current
          && msg.instanceId === instanceIdRef.current
          && msg.chatId === chatIdRef.current
        ) setGuidance(sanitizeEmbedGuidance(msg.guidance))
        return
      }
      if (
        msg.type !== CONTEXT_RESPONSE
        || msg.instanceId !== instanceIdRef.current
      ) return
      const resolver = pendingContextResolversRef.current.get(msg.nonce)
      if (resolver) {
        pendingContextResolversRef.current.delete(msg.nonce)
        resolver(msg.context || null)
      }
    }

    function onAuthExpired() {
      postToParent(AUTH_EXPIRING)
    }

    window.addEventListener('message', onMessage)
    window.addEventListener('mobius:chat-embed-auth-expired', onAuthExpired)
    handoffEmbedBootstrap(onMessage)
    // This route is lazy-loaded, so the iframe's document load may finish
    // before this effect installs its INIT listener. Tell the exact parent
    // WindowProxy when the receiver is live; no grant or identifier is sent
    // until then.
    if (parentRef.current && parentRef.current !== window) {
      parentRef.current.postMessage({ type: BOOTSTRAP_READY }, '*')
    }
    return () => {
      window.removeEventListener('message', onMessage)
      window.removeEventListener('mobius:chat-embed-auth-expired', onAuthExpired)
      if (refreshTimerRef.current) clearTimeout(refreshTimerRef.current)
      for (const resolve of pendingContextResolversRef.current.values()) resolve(null)
      pendingContextResolversRef.current.clear()
      clearEphemeralAuthSession()
      authorizedRef.current = false
      latestAuthorizationIdRef.current = null
    }
  }, []) // authorization state is held in refs after the one inert mount

  const pickOwnAgent = useCallback(together => postToParent(PICK_OWN_AGENT, { together }), [])
  const taskMoved = useCallback(() => postToParent(SHARED_TASK), [])
  const handOverDraft = useCallback(draft => postToParent(OWN_AGENT_DRAFT, { draft }), [])
  const ownDraftTaken = useCallback(() => setOwnAgent(current => ({ ...current, draft: '' })), [])

  // The shell reads at desktop density, and at its desktop reading sizes, when
  // its WINDOW is at least 1024px wide (lib/desktopDensity.js); its own
  // chats in frames do too. This frame sits beside a sidebar and can be
  // narrower than 1024px in a desktop window, so the page's decision, not the
  // frame's own width, decides its 1024px breakpoint. Both apply before the
  // chat first paints, or its message box would be drawn at one size and jump
  // to the other.
  useLayoutEffect(() => {
    if (!shellChat) return undefined
    const root = document.documentElement
    root.classList.add(DESKTOP_DENSITY_CLASS)
    return () => root.classList.remove(DESKTOP_DENSITY_CLASS)
  }, [shellChat])
  useLayoutEffect(() => {
    if (!shellChat || parentDesktop === null) return undefined
    return followDesktopBreakpoint(document, parentDesktop)
  }, [shellChat, parentDesktop])

  // Do not render a chat id, loading text, cached data or any active controls
  // before the server has established the exact scoped principal.
  if (!authorized || !chatId) return <div className="chat-embed" aria-hidden="true" />

  return (
    <ErrorBoundary
      label="chat-embed"
      recoveryKey={`chat-embed:${chatId}`}
      variant="fullscreen"
      canAskAgent={false}
      onReset={() => postToParent(ERROR, { error: 'render-crash' })}
    >
      <div className={`chat-embed${shellChat ? ' chat-embed--project' : ''}${ownAgent.picked ? ' chat-embed--own-agent' : ''}`}>
        <ChatView
          key={chatId}
          chatId={chatId}
          embedded
          embedGreeting={projectChat}
          readOnly={!operations.includes('chat:send')}
          embedOperations={operations}
          viewer={viewer}
          showPicker={picker}
          guidance={guidance}
          quickActions={quickActions}
          getContext={getContext}
          composerRequest={composerRequest}
          onComposerRequestHandled={() => setComposerRequest(null)}
          composerTop={receivedChat ? state => (
            <ReceivedComposerTop
              chatId={chatId}
              state={state}
              theirs={viewer.ownerHandle}
              own={ownAgent}
              onPick={pickOwnAgent}
              onDraft={handOverDraft}
              onTaskMoved={taskMoved}
              draftTaken={ownDraftTaken}
            />
          ) : viewer.role === 'guest' ? state => <SharedChatTop chatId={chatId} state={state} /> : null}
          onMessageStart={() => {
            armTurnDone()
            postToParent(MESSAGE_SENT)
          }}
          onStreamEnd={notifyTurnDone}
          onExternalRunEvent={handleExternalRunEvent}
          onSystemEvent={() => {}}
        />
      </div>
    </ErrorBoundary>
  )
}
